/* ==========================================================================
   APPLICATION STATE
   ========================================================================== */
const State = {
  currentTab: "tab-add",
  addMode: "magnet", // 'magnet' | 'file'
  selectedTorrentFile: null,
  torrents: [],
  jobs: [],
  history: [],
  activeMux: {},
  disk: null,
  selectedTorrentHash: null,
  selectedTmdbItem: null,
  tmdbResults: [],
  tmdbSnapshot: null,
  analysisId: 0,
  activeMuxJobId: null,
  fileDrafts: {}, // jobId -> { files, selectedIds }
  muxTrackDrafts: {}, // jobId -> { internalAudio, internalSubs, externalAudio, externalSubs }
  sseEventSource: null,
  filterJobsStatus: "all",
  isMuxingActive: false,
  mediaTypeLocked: false,
  formatLocked: false,
  episodeEdited: false,
  currentRecommendation: null
};

const $ = (id) => document.getElementById(id);

/* ==========================================================================
   TOAST NOTIFICATIONS
   ========================================================================== */
const Toast = {
  show(text, type = "info") {
    const c = $("toastContainer");
    const el = document.createElement("div");
    el.className = `toast-msg ${type === "error" ? "toast-err" : type === "success" ? "toast-ok" : type === "warn" ? "toast-warn" : ""}`;

    let icon = "ℹ️";
    if (type === "success") icon = "✅";
    if (type === "error") icon = "❌";
    if (type === "warn") icon = "⚠️";

    el.innerHTML = `<span>${icon}</span><span>${escapeHtml(text)}</span>`;
    c.appendChild(el);

    setTimeout(() => {
      el.style.opacity = "0";
      el.style.transform = "translateY(8px)";
      el.style.transition = "all 0.25s ease";
      setTimeout(() => el.remove(), 250);
    }, 4000);
  },
  success(msg) { this.show(msg, "success"); },
  error(msg) { this.show(msg, "error"); },
  warn(msg) { this.show(msg, "warn"); },
  info(msg) { this.show(msg, "info"); }
};

/* ==========================================================================
   MODAL DIALOG SYSTEM (GLASSMORPHISM)
   ========================================================================== */
const Modal = {
  confirm({
    title = "Подтверждение",
    message = "Вы уверены?",
    confirmText = "Подтвердить",
    cancelText = "Отмена",
    danger = false
  } = {}) {
    return new Promise((resolve) => {
      const old = document.getElementById("activeModalBackdrop");
      if (old) old.remove();

      const backdrop = document.createElement("div");
      backdrop.id = "activeModalBackdrop";
      backdrop.className = "modal-backdrop";

      const confirmClass = danger ? "btn btn-danger" : "btn btn-primary";

      backdrop.innerHTML = `
        <div class="modal-dialog" role="dialog" aria-modal="true" aria-labelledby="modalConfirmTitle">
          <div class="modal-header">
            <h3 class="modal-title" id="modalConfirmTitle">
              <span>${danger ? "⚠️" : "💬"}</span>
              <span>${escapeHtml(title)}</span>
            </h3>
            <button class="modal-close" type="button" aria-label="Закрыть" data-action="cancel">&times;</button>
          </div>
          <div class="modal-body">
            <div class="modal-message">${escapeHtml(message)}</div>
          </div>
          <div class="modal-footer">
            <button class="btn btn-ghost" type="button" data-action="cancel">${escapeHtml(cancelText)}</button>
            <button class="${confirmClass}" type="button" data-action="confirm">${escapeHtml(confirmText)}</button>
          </div>
        </div>
      `;

      function finish(res) {
        document.removeEventListener("keydown", onKey);
        backdrop.classList.remove("show");
        setTimeout(() => {
          backdrop.remove();
          resolve(res);
        }, 200);
      }

      function onKey(e) {
        if (e.key === "Escape") {
          e.preventDefault();
          finish(false);
        }
      }

      backdrop.addEventListener("click", (e) => {
        const btn = e.target.closest("[data-action]");
        if (btn) {
          const act = btn.getAttribute("data-action");
          finish(act === "confirm");
          return;
        }
        if (e.target === backdrop) {
          finish(false);
        }
      });

      document.addEventListener("keydown", onKey);
      document.body.appendChild(backdrop);
      requestAnimationFrame(() => {
        backdrop.classList.add("show");
        const autoFocusBtn = backdrop.querySelector(danger ? '[data-action="cancel"]' : '[data-action="confirm"]');
        if (autoFocusBtn) autoFocusBtn.focus();
      });
    });
  },

  deleteTorrent({ name = "", hash = "" } = {}) {
    return new Promise((resolve) => {
      const old = document.getElementById("activeModalBackdrop");
      if (old) old.remove();

      const backdrop = document.createElement("div");
      backdrop.id = "activeModalBackdrop";
      backdrop.className = "modal-backdrop";

      backdrop.innerHTML = `
        <div class="modal-dialog" role="dialog" aria-modal="true" aria-labelledby="modalDeleteTitle">
          <div class="modal-header">
            <h3 class="modal-title" id="modalDeleteTitle" style="color: #fca5a5;">
              <span>🗑️</span>
              <span>Удаление раздачи</span>
            </h3>
            <button class="modal-close" type="button" aria-label="Закрыть" data-action="cancel">&times;</button>
          </div>
          <div class="modal-body">
            <div class="modal-torrent-box">
              <div class="modal-torrent-title">${escapeHtml(name || "Раздача")}</div>
              ${hash ? `<div class="modal-torrent-hash">Hash: <code>${escapeHtml(hash)}</code></div>` : ""}
            </div>
            <div class="modal-question">Выберите способ удаления раздачи:</div>
            <div class="modal-delete-actions">
              <button class="btn btn-danger btn-block" type="button" data-action="both">
                🗑️ Удалить вместе с файлами
              </button>
              <button class="btn btn-secondary btn-block" type="button" data-action="torrent_only">
                📦 Только из клиента (файлы оставить)
              </button>
              <button class="btn btn-ghost btn-block" type="button" data-action="cancel">
                Отмена
              </button>
            </div>
          </div>
        </div>
      `;

      function finish(act) {
        document.removeEventListener("keydown", onKey);
        backdrop.classList.remove("show");
        setTimeout(() => {
          backdrop.remove();
          resolve(act);
        }, 200);
      }

      function onKey(e) {
        if (e.key === "Escape") {
          e.preventDefault();
          finish("cancel");
        }
      }

      backdrop.addEventListener("click", (e) => {
        const btn = e.target.closest("[data-action]");
        if (btn) {
          const act = btn.getAttribute("data-action");
          finish(act || "cancel");
          return;
        }
        if (e.target === backdrop) {
          finish("cancel");
        }
      });

      document.addEventListener("keydown", onKey);
      document.body.appendChild(backdrop);
      requestAnimationFrame(() => {
        backdrop.classList.add("show");
        const cancelBtn = backdrop.querySelector('[data-action="cancel"]');
        if (cancelBtn) cancelBtn.focus();
      });
    });
  },

  createJob({ cleanTitle = "", qbitCategory = "", detectedCategory = "movie", hash = "", analysis = {} } = {}) {
    return new Promise((resolve) => {
      const old = document.getElementById("activeModalBackdrop");
      if (old) old.remove();

      const backdrop = document.createElement("div");
      backdrop.id = "activeModalBackdrop";
      backdrop.className = "modal-backdrop";

      const initialCategory = qbitCategory || detectedCategory || "movie";
      const info = analysis.season_info || {};

      backdrop.innerHTML = `
        <div class="modal-dialog" role="dialog" aria-modal="true" aria-labelledby="modalCreateJobTitle">
          <div class="modal-header">
            <h3 class="modal-title" id="modalCreateJobTitle">
              <span>🚀</span>
              <span>Создать задачу автоимпорта</span>
            </h3>
            <button class="modal-close" type="button" aria-label="Закрыть" data-action="cancel">&times;</button>
          </div>
          <div class="modal-body" style="display: flex; flex-direction: column; gap: 14px;">
            <div>
              <label style="font-size: 12px; color: var(--muted); display: block; margin-bottom: 6px;">Название релиза</label>
              <input type="text" id="modalJobTitleInput" class="input" style="width: 100%;" value="${escapeHtml(cleanTitle)}">
            </div>
            <div>
              <div style="display: flex; justify-content: space-between; align-items: center; margin-bottom: 6px;">
                <label style="font-size: 12px; color: var(--muted); margin-bottom: 0;">Категория медиатеки</label>
                ${qbitCategory ? `<span style="font-size: 11px; color: #a78bfa; background: rgba(139, 92, 246, 0.15); padding: 2px 8px; border-radius: 999px;">Из qBit: ${escapeHtml(qbitCategory)}</span>` : ""}
              </div>
              <select id="modalJobMediaTypeSelect" class="input" style="width: 100%;">
                <option value="anime" ${initialCategory === "anime" ? "selected" : ""}>⛩️ Аниме (anime)</option>
                <option value="movie" ${initialCategory === "movie" ? "selected" : ""}>🎬 Фильм (movie)</option>
                <option value="tv" ${initialCategory === "tv" ? "selected" : ""}>📺 Сериал (tv)</option>
                <option value="cartoon" ${initialCategory === "cartoon" ? "selected" : ""}>🎨 Мультфильм (cartoon)</option>
              </select>
            </div>
            <div style="font-size: 11px; color: var(--muted); line-height: 1.4;">
              <label for="modalYear">Год премьеры</label><input id="modalYear" inputmode="numeric" value="${escapeHtml(analysis.year || '')}" oninput="validateYear(this)">
              ${analysis.season_year ? `Год сезона: ${escapeHtml(analysis.season_year)}` : ''}
              ${analysis.edition_year ? `Переиздание: ${escapeHtml(analysis.edition_year)}` : ''}
              <div id="modalFormatRow"><label for="modalFormat">Формат</label>
                <select id="modalFormat"><option value="movie">Фильм</option><option value="tv">Сериал</option></select>
              </div>
              <div id="modalEpisodes">
                <label for="modalSeason">Сезон</label><input id="modalSeason" type="number" min="0" max="999" oninput="this.dataset.edited='1'" value="${Number(info.season ?? 1)}">
                <label for="modalEpisode">Серия / первая серия</label><input id="modalEpisode" type="number" min="0" max="9999" oninput="this.dataset.edited='1'" value="${Number(info.episode ?? info.start_episode ?? 1)}">
                <label class="checkbox-row"><input id="modalPack" type="checkbox" ${info.season_pack ? 'checked' : ''}>Сезон целиком</label>
              </div>
              Хэш торрента: <code>${escapeHtml((hash || "").slice(0, 8))}</code>
              <label class="checkbox-row"><input id="modalReview" type="checkbox" ${analysis.conflict ? 'checked' : ''}>Проверить план импорта</label>
            </div>
          </div>
          <div class="modal-footer">
            <button class="btn btn-ghost" type="button" data-action="cancel">Отмена</button>
            <button class="btn btn-primary" type="button" data-action="confirm">🚀 Запустить импорт</button>
          </div>
        </div>
      `;

      function finish(res) {
        document.removeEventListener("keydown", onKey);
        backdrop.classList.remove("show");
        setTimeout(() => {
          backdrop.remove();
          resolve(res);
        }, 200);
      }

      function onKey(e) {
        if (e.key === "Escape") {
          e.preventDefault();
          finish(null);
        }
      }

      backdrop.addEventListener("click", (e) => {
        const btn = e.target.closest("[data-action]");
        if (btn) {
          const act = btn.getAttribute("data-action");
          if (act === "confirm") {
            const titleVal = (document.getElementById("modalJobTitleInput")?.value || "").trim() || cleanTitle;
            const typeVal = document.getElementById("modalJobMediaTypeSelect")?.value || initialCategory;
            if (!validateYear($('modalYear'))) return $('modalYear').reportValidity();
            finish({ title: titleVal, mediaType: typeVal, review: $('modalReview').checked,
              year:$('modalYear').value, format:$('modalFormat').value, season:$('modalSeason').value,
              locks:($('modalSeason').dataset.edited ? 1 : 0) | ($('modalEpisode').dataset.edited ? 6 : 0),
              episode:$('modalEpisode').value, pack:$('modalPack').checked });
          } else {
            finish(null);
          }
          return;
        }
        if (e.target === backdrop) {
          finish(null);
        }
      });

      document.addEventListener("keydown", onKey);
      document.body.appendChild(backdrop);
      const format = $('modalFormat');
      format.value = analysis.media_format || (initialCategory === 'anime' ? 'tv' : 'movie');
      function syncFormat() {
        const type = $('modalJobMediaTypeSelect').value;
        const fixed = type === 'movie' || type === 'tv';
        $('modalFormatRow').hidden = fixed;
        if (fixed) format.value = type;
        $('modalEpisodes').hidden = format.value !== 'tv';
      }
      $('modalJobMediaTypeSelect').onchange = syncFormat;
      format.onchange = syncFormat;
      syncFormat();
      requestAnimationFrame(() => {
        backdrop.classList.add("show");
        const inp = backdrop.querySelector("#modalJobTitleInput");
        if (inp) inp.focus();
      });
    });
  }
};
window.Modal = Modal;

/* ==========================================================================
   MEDIA TYPE RECOMMENDATION & LOCK SYSTEM
   ========================================================================== */
function toggleMediaTypeLock() {
  State.mediaTypeLocked = !State.mediaTypeLocked;
  if (!State.mediaTypeLocked) State.formatLocked = false;
  updateMediaTypeLockUi();
  Toast.info(State.mediaTypeLocked ? "Категория зафиксирована (автовыбор отключен)" : "Автовыбор категории включен");
}

function updateMediaTypeLockUi() {
  const btn = $("btnMediaTypeLock");
  const icon = $("mediaTypeLockIcon");
  if (!btn || !icon) return;
  if (State.mediaTypeLocked) {
    btn.classList.add("locked");
    btn.title = "Категория зафиксирована пользователем (кликните, чтобы включить автовыбор)";
    icon.textContent = "🔒";
  } else {
    btn.classList.remove("locked");
    btn.title = "Автовыбор категории активен (кликните, чтобы зафиксировать выбор)";
    icon.textContent = "🔓";
  }
}

function onMediaTypeUserChange(layout) {
  State.selectedTmdbItem = null;
  if (State.dates) State.dates.tmdb_id = 0;
  State.analysisId++;
  restoreAnalyzeButton();
  State.formatLocked = Boolean(layout);
  State.mediaTypeLocked = true;
  updateMediaTypeLockUi();
  onMediaTypeChange(layout || State.currentRecommendation?.format);
  $('recognitionSummary').hidden = true;
  State.tmdbSnapshot = null;
  State.lastTmdbWarning = '';
  renderTmdbResults([]);
}

function applyMediaTypeRecommendation() {
  if (!State.currentRecommendation) return;
  const targetVal = State.currentRecommendation.value;
  if (targetVal) {
    $("mediaType").value = targetVal;
    State.mediaTypeLocked = false;
    State.formatLocked = false;
    updateMediaTypeLockUi();
    onMediaTypeChange();
    handleAnalyze();
  }
}

/* ==========================================================================
   API REQUEST WRAPPER
   ========================================================================== */
