(() => {
  const root = document.getElementById('eduEditorRoot');
  const initialScript = document.getElementById('eeInitialState');
  if (!root || !initialScript) return;

  const projectId = Number(root.dataset.projectId);
  const baseUrl = `/movie-studio/educational-editor/${projectId}`;
  let state = JSON.parse(initialScript.textContent || '{}');
  let selectedSceneUid = (state.scenes && state.scenes[0]) ? state.scenes[0].scene_uid : null;

  // Autosave state
  let dirty = false;
  let saveTimer = null;
  let saveInFlight = false;
  let retryDelayMs = 3000;
  let retryTimer = null;

  // Preview playback state
  let previewMode = 'scene'; // 'scene' | 'full'
  let previewLang = (state.project && state.project.language_mode === 'pcm') ? 'pcm' : 'en';
  let isPlaying = false;
  let playheadTime = 0; // seconds in current preview mode
  let lastTickTs = null;
  let rafId = null;
  let activeAudioSceneUid = null;
  let activeVideoSceneUid = null;
  let mediaModalTarget = 'main'; // 'main' | 'overlay'
  let activeRenderPollTimer = null;
  let currentMobilePane = 'storyboard';

  // DOM helpers
  const $ = (id) => document.getElementById(id);
  const esc = (s) => String(s ?? '').replace(/[&<>"']/g, (c) => (
    { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]
  ));

  function getSelectedScene() {
    if (!state.scenes || !state.scenes.length) return null;
    return state.scenes.find((s) => s.scene_uid === selectedSceneUid) || state.scenes[0];
  }

  function recalcTimelineBounds() {
    let cursor = 0;
    (state.scenes || []).forEach((sc, idx) => {
      sc.order_index = idx;
      sc.scene_number = idx + 1;
      const dur = Math.max(2, Number(sc.duration_seconds) || 8);
      sc.duration_seconds = Math.round(dur * 100) / 100;
      sc.timeline_start = Math.round(cursor * 100) / 100;
      cursor += sc.duration_seconds;
      sc.timeline_end = Math.round(cursor * 100) / 100;
    });
    if (state.project) {
      state.project.total_duration_seconds = Math.round(cursor * 100) / 100;
    }
    return cursor;
  }

  function formatTime(sec) {
    const s = Math.max(0, Number(sec) || 0);
    const mins = Math.floor(s / 60);
    const rem = s - mins * 60;
    return `${String(mins).padStart(2, '0')}:${rem.toFixed(1).padStart(4, '0')}`;
  }

  function setSavePill(mode, text) {
    const pill = $('eeSaveIndicator');
    if (!pill) return;
    pill.classList.remove('is-saving', 'is-saved', 'is-error');
    if (mode === 'saving') {
      pill.classList.add('is-saving');
      pill.innerHTML = `<i class="fa-solid fa-spinner fa-spin"></i> ${esc(text || 'Saving...')}`;
    } else if (mode === 'error') {
      pill.classList.add('is-error');
      pill.innerHTML = `<i class="fa-solid fa-triangle-exclamation"></i> ${esc(text || 'Save failed')}`;
    } else {
      pill.classList.add('is-saved');
      pill.innerHTML = `<i class="fa-solid fa-circle-check"></i> ${esc(text || 'All changes saved')}`;
    }
  }

  function showBanner(html, tone = 'info') {
    const banner = $('eeStatusBanner');
    if (!banner) return;
    if (!html) {
      banner.classList.add('d-none');
      banner.innerHTML = '';
      return;
    }
    banner.classList.remove('d-none');
    banner.style.borderColor = tone === 'danger' ? 'rgba(239,68,68,.55)' :
      tone === 'success' ? 'rgba(16,185,129,.5)' : 'rgba(214,173,101,.4)';
    banner.innerHTML = html;
  }

  async function apiJson(url, options = {}) {
    const opts = {
      headers: { 'Accept': 'application/json', ...(options.headers || {}) },
      ...options,
    };
    if (opts.body && !(opts.body instanceof FormData) && typeof opts.body !== 'string') {
      opts.headers['Content-Type'] = 'application/json';
      opts.body = JSON.stringify(opts.body);
    }
    const resp = await fetch(url, opts);
    let data = {};
    try { data = await resp.json(); } catch (_) {}
    return { resp, data };
  }

  function markDirty(invalidateApproval = true) {
    dirty = true;
    recalcTimelineBounds();
    if (invalidateApproval && state.project && state.project.status === 'approved') {
      state.project.status = 'draft';
      state.project.approved_version_id = null;
      renderHeader();
    }
    setSavePill('saving', 'Unsaved edits...');
    if (saveTimer) clearTimeout(saveTimer);
    saveTimer = setTimeout(() => persistSave('autosave'), 1100);
  }

  function buildSavePayload(saveType) {
    return {
      save_type: saveType,
      client_revision: state.project ? state.project.revision : 1,
      project: {
        title: state.project.title,
        course: state.project.course,
        sop_text: state.project.sop_text,
        language_mode: state.project.language_mode,
        visual_mode: state.project.visual_mode,
        voice_id: state.project.voice_id,
      },
      timeline: state.timeline,
      scenes: (state.scenes || []).map((s) => ({
        id: s.id,
        scene_uid: s.scene_uid,
        title: s.title,
        description: s.description,
        visual_direction: s.visual_direction,
        callout: s.callout,
        vo_en: s.vo_en,
        vo_pcm: s.vo_pcm,
        voice_id: s.voice_id,
        duration_seconds: s.duration_seconds,
        transition_type: s.transition_type,
        transition_duration: s.transition_duration,
        audio_offset_seconds: s.audio_offset_seconds,
        active_asset_id: s.active_asset_id,
        overlay_asset_id: s.overlay_asset_id,
        overlay_settings: s.overlay_settings,
        subtitles: s.subtitles,
        auto_sync_subtitles: s.subtitle_status !== 'edited',
      })),
    };
  }

  async function persistSave(saveType = 'autosave') {
    if (saveInFlight) {
      if (saveType === 'manual') {
        setTimeout(() => persistSave('manual'), 250);
      }
      return;
    }
    if (!dirty && saveType === 'autosave') return;

    saveInFlight = true;
    if (retryTimer) { clearTimeout(retryTimer); retryTimer = null; }
    setSavePill('saving', saveType === 'manual' ? 'Saving checkpoint...' : 'Saving...');

    try {
      const { resp, data } = await apiJson(`${baseUrl}/save`, {
        method: 'POST',
        body: buildSavePayload(saveType),
      });

      if (resp.status === 409 && data.stale_revision && data.current_state) {
        // Newer revision exists; adopt server revision & keep pending local edits if dirty
        state.project.revision = data.current_state.project.revision;
        setSavePill('saving', 'Syncing latest revision...');
        saveInFlight = false;
        return persistSave(saveType);
      }

      if (!resp.ok || !data.ok) {
        throw new Error(data.error || 'Could not save changes.');
      }

      const prevSelected = selectedSceneUid;
      applyServerState(data, { preserveSelectedUid: prevSelected });
      dirty = false;
      retryDelayMs = 3000;
      setSavePill('saved', saveType === 'manual' && data.version_created
        ? `Saved v${data.version_created}` : 'All changes saved');
    } catch (err) {
      setSavePill('error', `Save failed (${err.message || 'network'}) — retrying`);
      const wait = retryDelayMs;
      retryDelayMs = Math.min(20000, retryDelayMs * 2);
      retryTimer = setTimeout(() => {
        if (dirty) persistSave('autosave');
      }, wait);
    } finally {
      saveInFlight = false;
    }
  }

  function applyServerState(newState, opts = {}) {
    if (!newState || !newState.project) return;
    state = newState;
    recalcTimelineBounds();
    if (opts.preserveSelectedUid && state.scenes.some((s) => s.scene_uid === opts.preserveSelectedUid)) {
      selectedSceneUid = opts.preserveSelectedUid;
    } else if (!getSelectedScene() && state.scenes.length) {
      selectedSceneUid = state.scenes[0].scene_uid;
    }
    renderAll();
  }

  // Rendering UI
  function renderHeader() {
    const p = state.project || {};
    if ($('eeProjectTitle') && document.activeElement !== $('eeProjectTitle')) {
      $('eeProjectTitle').value = p.title || '';
    }
    if ($('eeProjectSummaryMeta')) {
      $('eeProjectSummaryMeta').textContent = p.course || 'Educational Studio';
    }
    if ($('eeTotalDurationLabel')) {
      $('eeTotalDurationLabel').textContent = `${Number(p.total_duration_seconds || 0).toFixed(1)}s`;
    }
    if ($('eeVersionBadge')) {
      $('eeVersionBadge').textContent = `v${p.current_version_number || 1}`;
    }
    const statusBadge = $('eeProjectStatusBadge');
    if (statusBadge) {
      const st = String(p.status || 'draft');
      statusBadge.textContent = st.replace(/_/g, ' ').toUpperCase();
      statusBadge.className = 'badge ' + (
        st === 'ready' ? 'bg-success' :
        st === 'approved' ? 'bg-info text-dark' :
        st === 'failed' ? 'bg-danger' : 'bg-warning text-dark'
      );
    }
    const produceBtn = $('eeProduceBtn');
    const quote = state.production_cost_estimate || {};
    if (produceBtn) {
      const isApproved = p.status === 'approved';
      produceBtn.disabled = !isApproved || p.status === 'queued' || p.status === 'rendering';
      produceBtn.title = isApproved
        ? `Produce Final Video (${quote.total_credits ?? state.credit_estimate ?? 5} credits)`
        : 'Approve the edited project first to unlock final production';
      produceBtn.innerHTML = `<i class="fa-solid fa-film me-1"></i>Produce Final Video (${quote.total_credits ?? state.credit_estimate ?? 5} cr)`;
    }
    const approveBtn = $('eeApproveBtn');
    if (approveBtn) {
      if (p.status === 'approved') {
        approveBtn.className = 'btn btn-sm btn-success';
        approveBtn.innerHTML = '<i class="fa-solid fa-circle-check me-1"></i>Approved';
      } else {
        approveBtn.className = 'btn btn-sm btn-outline-warning';
        approveBtn.innerHTML = '<i class="fa-solid fa-check-double me-1"></i>Approve';
      }
    }
  }

  function renderStoryboard() {
    const list = $('eeStoryboardList');
    if (!list) return;
    const scenes = state.scenes || [];
    if ($('eeSceneCount')) $('eeSceneCount').textContent = String(scenes.length);

    list.innerHTML = scenes.map((sc, idx) => {
      const isSel = sc.scene_uid === selectedSceneUid;
      const asset = sc.active_asset;
      let thumbHtml = `<div class="d-flex align-items-center justify-content-center h-100 text-muted small">No visual</div>`;
      if (asset) {
        if (asset.asset_kind === 'video' && asset.source_type !== 'generated_demo') {
          thumbHtml = `<video src="${esc(asset.url)}" muted preload="metadata" playsinline></video>`;
        } else {
          thumbHtml = `<img src="${esc(asset.thumbnail_url || asset.url)}" alt="Scene ${sc.scene_number}">`;
        }
      }
      const assetBadge = asset
        ? (asset.is_ai_generated ? '<span class="ee-mini-badge ai">AI Asset</span>'
          : asset.source_type === 'uploaded' ? '<span class="ee-mini-badge ok">Uploaded</span>'
          : asset.source_type === 'stock_search' ? '<span class="ee-mini-badge ok">Stock</span>'
          : '<span class="ee-mini-badge">Demo</span>')
        : '<span class="ee-mini-badge warn">Missing Media</span>';

      const subBadge = sc.subtitle_status === 'edited'
        ? '<span class="ee-mini-badge ok">Subs Edited</span>'
        : sc.subtitle_status === 'synced'
        ? '<span class="ee-mini-badge ok">Subs Synced</span>'
        : '<span class="ee-mini-badge warn">No Subs</span>';

      const voSnippet = (previewLang === 'pcm' ? (sc.vo_pcm || sc.vo_en) : (sc.vo_en || sc.vo_pcm)) || '';

      return `
        <article class="ee-scene-card ${isSel ? 'is-selected' : ''}" draggable="true" data-scene-id="${sc.id}" data-scene-uid="${esc(sc.scene_uid)}">
          <div class="ee-scene-thumb">
            ${thumbHtml}
            <span class="ee-scene-num-badge">Scene ${sc.scene_number}</span>
            <span class="ee-scene-dur-badge">${Number(sc.duration_seconds).toFixed(1)}s</span>
          </div>
          <div class="ee-scene-title">${esc(sc.title)}</div>
          <div class="ee-scene-snippet">${esc(voSnippet || sc.description)}</div>
          <div class="ee-badge-row">${assetBadge}${subBadge}<span class="ee-mini-badge">${esc(sc.transition_type)}</span></div>
          <div class="ee-scene-card-actions">
            <button type="button" class="btn btn-xs btn-outline-light py-0 px-2 ee-act-up" title="Move earlier" ${idx === 0 ? 'disabled' : ''}>↑</button>
            <button type="button" class="btn btn-xs btn-outline-light py-0 px-2 ee-act-down" title="Move later" ${idx === scenes.length - 1 ? 'disabled' : ''}>↓</button>
            <button type="button" class="btn btn-xs btn-outline-warning py-0 px-2 ee-act-media">Media</button>
            <button type="button" class="btn btn-xs btn-outline-info py-0 px-2 ee-act-preview">Play</button>
            <button type="button" class="btn btn-xs btn-outline-light py-0 px-2 ee-act-dup" title="Duplicate"><i class="fa-solid fa-copy"></i></button>
            <button type="button" class="btn btn-xs btn-outline-danger py-0 px-2 ee-act-del" title="Delete" ${scenes.length <= 1 ? 'disabled' : ''}><i class="fa-solid fa-trash"></i></button>
          </div>
        </article>
      `;
    }).join('');

    // Wire events on scene cards
    list.querySelectorAll('.ee-scene-card').forEach((card) => {
      const scId = Number(card.dataset.sceneId);
      const scUid = card.dataset.sceneUid;

      card.addEventListener('click', (e) => {
        if (e.target.closest('button')) return;
        selectScene(scUid, { jumpPlayhead: true });
      });
      card.querySelector('.ee-act-up')?.addEventListener('click', () => moveSceneBy(scId, -1));
      card.querySelector('.ee-act-down')?.addEventListener('click', () => moveSceneBy(scId, 1));
      card.querySelector('.ee-act-dup')?.addEventListener('click', () => duplicateScene(scId));
      card.querySelector('.ee-act-del')?.addEventListener('click', () => deleteScene(scId));
      card.querySelector('.ee-act-media')?.addEventListener('click', () => {
        selectScene(scUid);
        openMediaModal('main');
      });
      card.querySelector('.ee-act-preview')?.addEventListener('click', () => {
        selectScene(scUid, { jumpPlayhead: true });
        setPreviewMode('scene');
        playheadTime = 0;
        startPlayback();
      });

      card.addEventListener('dragstart', (e) => {
        e.dataTransfer.setData('text/plain', String(scId));
      });
      card.addEventListener('dragover', (e) => e.preventDefault());
      card.addEventListener('drop', (e) => {
        e.preventDefault();
        const draggedId = Number(e.dataTransfer.getData('text/plain'));
        if (draggedId && draggedId !== scId) {
          reorderToTarget(draggedId, scId);
        }
      });
    });
  }

  function renderInspector() {
    const sc = getSelectedScene();
    if (!sc) return;

    if ($('eeSceneTitle') && document.activeElement !== $('eeSceneTitle')) $('eeSceneTitle').value = sc.title || '';
    if ($('eeSceneDescription') && document.activeElement !== $('eeSceneDescription')) $('eeSceneDescription').value = sc.description || '';
    if ($('eeSceneCallout') && document.activeElement !== $('eeSceneCallout')) $('eeSceneCallout').value = sc.callout || '';
    if ($('eeSceneDuration') && document.activeElement !== $('eeSceneDuration')) $('eeSceneDuration').value = sc.duration_seconds;
    if ($('eeSceneTransition')) $('eeSceneTransition').value = sc.transition_type || 'crossfade';
    if ($('eeSceneTransitionDur') && document.activeElement !== $('eeSceneTransitionDur')) $('eeSceneTransitionDur').value = sc.transition_duration ?? 0.5;

    const asset = sc.active_asset;
    if ($('eeActiveAssetTitle')) $('eeActiveAssetTitle').textContent = asset ? (asset.title || asset.source_type) : 'No asset selected';
    if ($('eeActiveAssetSourceBadge')) {
      $('eeActiveAssetSourceBadge').textContent = asset ? (({uploaded:'Your upload',stock_search:'Library media',existing_library:'Saved media',generated_demo:'Demo visual'}[asset.source_type] || 'Saved media') : 'missing';
    }
    if ($('eeClearOverlayBtn')) {
      $('eeClearOverlayBtn').classList.toggle('d-none', !sc.overlay_asset_id);
    }

    if ($('eeSceneVoEn') && document.activeElement !== $('eeSceneVoEn')) $('eeSceneVoEn').value = sc.vo_en || '';
    if ($('eeSceneVoPcm') && document.activeElement !== $('eeSceneVoPcm')) $('eeSceneVoPcm').value = sc.vo_pcm || '';
    if ($('eeSceneVoice')) $('eeSceneVoice').value = sc.voice_id || state.project.voice_id || 'en-NG-AbeoNeural';
    if ($('eeSceneAudioOffset') && document.activeElement !== $('eeSceneAudioOffset')) $('eeSceneAudioOffset').value = sc.audio_offset_seconds || 0;

    if ($('eeSceneAudioEnInfo')) {
      $('eeSceneAudioEnInfo').textContent = sc.narration_en_url
        ? `Synthesized EN audio ready (${Number(sc.narration_en_duration || 0).toFixed(1)}s)`
        : 'Audio will synthesize on demand or during production';
    }
    if ($('eeSceneAudioPcmInfo')) {
      $('eeSceneAudioPcmInfo').textContent = sc.narration_pcm_url
        ? `Synthesized Pidgin audio ready (${Number(sc.narration_pcm_duration || 0).toFixed(1)}s)`
        : 'Audio will synthesize on demand or during production';
    }

    renderSubtitleCues();
    renderProjectSettingsAndMusic();
    renderVersionsList();
  }

  function renderSubtitleCues() {
    const container = $('eeSubtitleCuesList');
    const sc = getSelectedScene();
    if (!container || !sc) return;
    const cues = sc.subtitles || [];
    if (!cues.length) {
      container.innerHTML = `<div class="small text-muted p-2 border rounded" style="border-color:var(--ee-border)!important;">No subtitle cues yet. Click "Auto-Sync from Narration" or "+ Cue".</div>`;
      return;
    }
    container.innerHTML = cues.map((cue, idx) => `
      <div class="p-2 rounded border" style="border-color:var(--ee-border)!important;background:var(--ee-surface);" data-cue-idx="${idx}">
        <div class="d-flex gap-1 align-items-center mb-1">
          <select class="form-select form-select-sm ee-cue-lang" style="width:76px;">
            <option value="en" ${cue.lang === 'en' ? 'selected' : ''}>EN</option>
            <option value="pcm" ${cue.lang === 'pcm' ? 'selected' : ''}>PCM</option>
          </select>
          <input type="number" step="0.1" min="0" class="form-control form-control-sm ee-cue-start" value="${Number(cue.start).toFixed(1)}" aria-label="Cue start seconds">
          <span class="small text-muted">→</span>
          <input type="number" step="0.1" min="0.2" class="form-control form-control-sm ee-cue-end" value="${Number(cue.end).toFixed(1)}" aria-label="Cue end seconds">
          <button type="button" class="btn btn-xs btn-outline-danger ee-cue-del" title="Remove cue">×</button>
        </div>
        <input type="text" class="form-control form-control-sm ee-cue-text" value="${esc(cue.text)}" maxlength="500" aria-label="Subtitle text">
      </div>
    `).join('');

    container.querySelectorAll('[data-cue-idx]').forEach((row) => {
      const idx = Number(row.dataset.cueIdx);
      const updateCue = () => {
        const cue = sc.subtitles[idx];
        if (!cue) return;
        cue.lang = row.querySelector('.ee-cue-lang').value;
        cue.start = Math.max(0, Number(row.querySelector('.ee-cue-start').value) || 0);
        cue.end = Math.max(cue.start + 0.2, Number(row.querySelector('.ee-cue-end').value) || cue.start + 2);
        cue.text = row.querySelector('.ee-cue-text').value;
        sc.subtitle_status = 'edited';
        markDirty();
        renderTimeline();
      };
      row.querySelector('.ee-cue-lang').addEventListener('change', updateCue);
      row.querySelector('.ee-cue-start').addEventListener('input', updateCue);
      row.querySelector('.ee-cue-end').addEventListener('input', updateCue);
      row.querySelector('.ee-cue-text').addEventListener('input', updateCue);
      row.querySelector('.ee-cue-del').addEventListener('click', () => {
        sc.subtitles.splice(idx, 1);
        sc.subtitle_status = sc.subtitles.length ? 'edited' : 'missing';
        markDirty();
        renderSubtitleCues();
        renderStoryboard();
        renderTimeline();
      });
    });
  }

  function renderProjectSettingsAndMusic() {
    const p = state.project || {};
    const tl = state.timeline || {};
    const music = tl.music || {};
    if ($('eeProjectCourse') && document.activeElement !== $('eeProjectCourse')) $('eeProjectCourse').value = p.course || '';
    if ($('eeProjectLangMode')) $('eeProjectLangMode').value = p.language_mode || 'en';
    if ($('eeProjectVoice')) $('eeProjectVoice').value = p.voice_id || 'en-NG-AbeoNeural';
    if ($('eeProjectSop') && document.activeElement !== $('eeProjectSop')) $('eeProjectSop').value = p.sop_text || '';
    if ($('eeMusicTrackName')) {
      $('eeMusicTrackName').textContent = music.url ? (music.title || 'Attached music track') : 'No background music attached';
    }
    if ($('eeMusicVolume')) $('eeMusicVolume').value = music.volume ?? 0.15;
    if ($('eeMusicStart') && document.activeElement !== $('eeMusicStart')) $('eeMusicStart').value = music.start_time ?? 0;
    if ($('eeClearMusicBtn')) $('eeClearMusicBtn').classList.toggle('d-none', !music.url);
  }

  function renderVersionsList() {
    const container = $('eeVersionsList');
    if (!container) return;
    const versions = state.versions || [];
    container.innerHTML = versions.map((v) => `
      <div class="p-2 rounded border d-flex justify-content-between align-items-start gap-2" style="border-color:var(--ee-border)!important;background:var(--ee-surface);">
        <div class="min-w-0">
          <div class="small fw-bold text-white">v${v.version_number} · ${esc(v.save_type)} ${v.is_approved ? '<span class="badge bg-info text-dark">Approved</span>' : ''}</div>
          <div class="small text-muted">${esc(v.change_summary)}</div>
          <div class="text-muted" style="font-size:.7rem;">${v.created_at ? new Date(v.created_at).toLocaleString() : ''}</div>
        </div>
        <button type="button" class="btn btn-sm btn-outline-warning ee-restore-ver-btn" data-version-id="${v.id}">Restore</button>
      </div>
    `).join('');
    container.querySelectorAll('.ee-restore-ver-btn').forEach((btn) => {
      btn.addEventListener('click', () => restoreVersion(Number(btn.dataset.versionId)));
    });
  }

  // Multi-Track Timeline Renderer
  function renderTimeline() {
    const scenes = state.scenes || [];
    const totalDur = Math.max(10, recalcTimelineBounds());
    const pxPerSec = Number($('eeTimelineZoom')?.value || 20);
    const laneWidth = Math.max(600, Math.round(totalDur * pxPerSec) + 40);

    if ($('eeTimelineSummary')) {
      $('eeTimelineSummary').textContent = `${scenes.length} scene(s) · ${totalDur.toFixed(1)}s total`;
    }
    const canvas = $('eeTimelineCanvas');
    if (canvas) canvas.style.width = `${laneWidth + 156}px`;

    // Ruler ticks every 5 or 10 seconds
    const ruler = $('eeTimelineRuler');
    if (ruler) {
      const step = pxPerSec >= 24 ? 5 : 10;
      let ticks = '';
      for (let t = 0; t <= totalDur; t += step) {
        ticks += `<div class="ee-ruler-tick" style="left:${Math.round(t * pxPerSec)}px;">${formatTime(t)}</div>`;
      }
      ruler.innerHTML = ticks;
    }

    const trackVideo = $('eeTrackVideo');
    const trackOverlays = $('eeTrackOverlays');
    const trackNarration = $('eeTrackNarration');
    const trackMusic = $('eeTrackMusic');
    const trackSubtitles = $('eeTrackSubtitles');
    const trackTransitions = $('eeTrackTransitions');

    if (!trackVideo) return;

    trackVideo.innerHTML = '';
    trackOverlays.innerHTML = '';
    trackNarration.innerHTML = '';
    trackSubtitles.innerHTML = '';
    trackTransitions.innerHTML = '';

    scenes.forEach((sc, idx) => {
      const left = Math.round(sc.timeline_start * pxPerSec);
      const width = Math.max(36, Math.round(sc.duration_seconds * pxPerSec) - 2);
      const isSel = sc.scene_uid === selectedSceneUid;

      // 1. Main Video block
      const vClip = document.createElement('div');
      vClip.className = `ee-tl-clip video ${isSel ? 'is-selected' : ''}`;
      vClip.style.left = `${left}px`;
      vClip.style.width = `${width}px`;
      vClip.draggable = true;
      vClip.innerHTML = `<span class="text-truncate">#${sc.scene_number} ${esc(sc.title)} (${sc.duration_seconds}s)</span><span class="ee-resize-handle" title="Drag to adjust duration"></span>`;
      vClip.addEventListener('click', (e) => {
        if (e.target.classList.contains('ee-resize-handle')) return;
        selectScene(sc.scene_uid, { jumpPlayhead: true });
      });
      vClip.addEventListener('dragstart', (e) => e.dataTransfer.setData('text/plain', String(sc.id)));
      vClip.addEventListener('dragover', (e) => e.preventDefault());
      vClip.addEventListener('drop', (e) => {
        e.preventDefault();
        const draggedId = Number(e.dataTransfer.getData('text/plain'));
        if (draggedId && draggedId !== sc.id) reorderToTarget(draggedId, sc.id);
      });

      // Duration resize handle
      const handle = vClip.querySelector('.ee-resize-handle');
      handle.addEventListener('mousedown', (e) => {
        e.stopPropagation();
        e.preventDefault();
        const startX = e.clientX;
        const startDur = sc.duration_seconds;
        const onMove = (ev) => {
          const deltaPx = ev.clientX - startX;
          const nextDur = Math.max(2, Math.min(600, Math.round((startDur + deltaPx / pxPerSec) * 2) / 2));
          sc.duration_seconds = nextDur;
          recalcTimelineBounds();
          renderTimeline();
          renderInspector();
          renderHeader();
        };
        const onUp = () => {
          window.removeEventListener('mousemove', onMove);
          window.removeEventListener('mouseup', onUp);
          renderStoryboard();
          markDirty();
        };
        window.addEventListener('mousemove', onMove);
        window.addEventListener('mouseup', onUp);
      });
      trackVideo.appendChild(vClip);

      // 2. Overlay block
      if (sc.overlay_asset_id && sc.overlay_asset) {
        const oClip = document.createElement('div');
        oClip.className = 'ee-tl-clip overlay';
        oClip.style.left = `${left}px`;
        oClip.style.width = `${width}px`;
        oClip.textContent = sc.overlay_asset.title || 'Overlay';
        oClip.addEventListener('click', () => selectScene(sc.scene_uid));
        trackOverlays.appendChild(oClip);
      }

      // 3. Narration block
      const offsetPx = Math.round((Number(sc.audio_offset_seconds) || 0) * pxPerSec);
      const aDur = Number(previewLang === 'pcm' ? sc.narration_pcm_duration : sc.narration_en_duration) || (sc.duration_seconds - (sc.audio_offset_seconds || 0));
      const aWidth = Math.max(24, Math.min(width - offsetPx, Math.round(aDur * pxPerSec)));
      const aClip = document.createElement('div');
      aClip.className = 'ee-tl-clip audio';
      aClip.style.left = `${left + offsetPx}px`;
      aClip.style.width = `${aWidth}px`;
      aClip.textContent = `VO ${sc.scene_number}${sc.audio_offset_seconds ? ` (+${sc.audio_offset_seconds}s)` : ''}`;
      aClip.addEventListener('click', () => {
        selectScene(sc.scene_uid, { jumpPlayhead: true });
        activateInspectorTab('script');
      });
      trackNarration.appendChild(aClip);

      // 5. Subtitle cues
      (sc.subtitles || []).filter((c) => c.lang === previewLang || sc.subtitles.every((x) => x.lang !== previewLang)).forEach((cue) => {
        const cLeft = left + Math.round(Number(cue.start || 0) * pxPerSec);
        const cWidth = Math.max(16, Math.round((Number(cue.end || 2) - Number(cue.start || 0)) * pxPerSec));
        const sClip = document.createElement('div');
        sClip.className = 'ee-tl-clip subtitle';
        sClip.style.left = `${cLeft}px`;
        sClip.style.width = `${cWidth}px`;
        sClip.textContent = cue.text;
        sClip.title = cue.text;
        sClip.addEventListener('click', () => {
          selectScene(sc.scene_uid);
          activateInspectorTab('subtitles');
        });
        trackSubtitles.appendChild(sClip);
      });

      // 6. Transitions between scenes
      if (idx < scenes.length - 1) {
        const tClip = document.createElement('div');
        tClip.className = 'ee-tl-clip transition';
        tClip.style.left = `${left + width - 22}px`;
        tClip.style.width = '44px';
        tClip.textContent = sc.transition_type === 'cut' ? 'CUT' : sc.transition_type.slice(0, 4).toUpperCase();
        tClip.title = `${sc.transition_type} (${sc.transition_duration}s)`;
        tClip.addEventListener('click', () => {
          selectScene(sc.scene_uid);
          activateInspectorTab('scene');
        });
        trackTransitions.appendChild(tClip);
      }
    });

    // 4. Music Track
    const music = (state.timeline && state.timeline.music) || {};
    trackMusic.innerHTML = '';
    if (music.url) {
      const mStart = Math.round(Number(music.start_time || 0) * pxPerSec);
      const mClip = document.createElement('div');
      mClip.className = 'ee-tl-clip music';
      mClip.style.left = `${mStart}px`;
      mClip.style.width = `${Math.max(80, Math.round(totalDur * pxPerSec) - mStart)}px`;
      mClip.textContent = `♪ ${music.title || 'Background Music'} (${Math.round((music.volume ?? 0.15) * 100)}%)`;
      mClip.addEventListener('click', () => activateInspectorTab('music'));
      trackMusic.appendChild(mClip);
    }

    updateTimelinePlayhead();
  }

  function updateTimelinePlayhead() {
    const ph = $('eeTimelinePlayhead');
    const pxPerSec = Number($('eeTimelineZoom')?.value || 20);
    if (!ph) return;
    const sc = getSelectedScene();
    const globalTime = previewMode === 'full'
      ? playheadTime
      : ((sc ? sc.timeline_start : 0) + playheadTime);
    const labelOffset = window.innerWidth <= 767 ? 104 : 148;
    ph.style.left = `${labelOffset + Math.round(globalTime * pxPerSec)}px`;
  }

  // Synchronized Preview Engine (Zero Credits)
  function getPreviewDuration() {
    if (previewMode === 'full') return Math.max(1, state.project.total_duration_seconds || 1);
    const sc = getSelectedScene();
    return Math.max(1, sc ? sc.duration_seconds : 1);
  }

  function resolveSceneAtTime(t) {
    if (previewMode === 'scene') {
      const sc = getSelectedScene();
      return { scene: sc, localTime: Math.max(0, Math.min(sc ? sc.duration_seconds : 0, t)) };
    }
    const scenes = state.scenes || [];
    for (const sc of scenes) {
      if (t >= sc.timeline_start && t < sc.timeline_end) {
        return { scene: sc, localTime: t - sc.timeline_start };
      }
    }
    const last = scenes[scenes.length - 1] || null;
    return { scene: last, localTime: last ? last.duration_seconds : 0 };
  }

  function drawDemoCanvas(scene, localTime) {
    const canvas = $('eePreviewCanvas');
    if (!canvas) return;
    const ctx = canvas.getContext('2d');
    const w = canvas.width;
    const h = canvas.height;
    const plan = (scene.active_asset && scene.active_asset.attribution && scene.active_asset.attribution.demo_plan) || {};
    const steps = Array.isArray(plan.steps) ? plan.steps : [];
    const progress = Math.max(0, Math.min(1, localTime / Math.max(1, scene.duration_seconds)));
    const activeStepIdx = steps.length ? Math.min(steps.length - 1, Math.floor(progress * steps.length)) : 0;

    // Background gradient + grid
    const grad = ctx.createLinearGradient(0, 0, w, h);
    grad.addColorStop(0, '#0a1220');
    grad.addColorStop(1, '#162238');
    ctx.fillStyle = grad;
    ctx.fillRect(0, 0, w, h);

    ctx.strokeStyle = 'rgba(56, 189, 248, 0.08)';
    ctx.lineWidth = 1;
    for (let x = 0; x < w; x += 64) {
      ctx.beginPath(); ctx.moveTo(x, 0); ctx.lineTo(x, h); ctx.stroke();
    }
    for (let y = 0; y < h; y += 64) {
      ctx.beginPath(); ctx.moveTo(0, y); ctx.lineTo(w, y); ctx.stroke();
    }

    // Headline card (leave top band clear for preview header pill)
    ctx.fillStyle = '#142034';
    ctx.strokeStyle = '#334155';
    ctx.lineWidth = 2;
    ctx.beginPath();
    ctx.roundRect(60, 108, w - 120, 112, 18);
    ctx.fill();
    ctx.stroke();

    ctx.fillStyle = '#f5c65d';
    ctx.font = '700 20px Inter, sans-serif';
    ctx.fillText((plan.mode || 'DEMONSTRATION').replace(/_/g, ' ').toUpperCase(), 92, 146);

    ctx.fillStyle = '#f8fafc';
    ctx.font = '800 32px Inter, sans-serif';
    ctx.fillText((scene.title || plan.headline || 'Educational Scene').slice(0, 44), 92, 192);

    // Animated step nodes
    if (steps.length) {
      const cardW = Math.floor((w - 140 - (steps.length - 1) * 18) / steps.length);
      steps.forEach((step, i) => {
        const x = 70 + i * (cardW + 18);
        const y = 260;
        const active = i === activeStepIdx;
        const done = i < activeStepIdx;

        ctx.fillStyle = active ? '#1e3252' : '#121d30';
        ctx.strokeStyle = active ? '#f5c65d' : done ? '#34d399' : '#2c3d59';
        ctx.lineWidth = active ? 3 : 1.5;
        ctx.beginPath();
        ctx.roundRect(x, y, cardW, 250, 16);
        ctx.fill();
        ctx.stroke();

        ctx.fillStyle = active ? '#f5c65d' : done ? '#34d399' : '#94a3b8';
        ctx.font = '700 18px Inter, sans-serif';
        ctx.fillText(`STEP ${i + 1}`, x + 20, y + 42);

        ctx.fillStyle = '#f8fafc';
        ctx.font = '700 22px Inter, sans-serif';
        ctx.fillText(String(step.label || '').slice(0, 20), x + 20, y + 84);

        ctx.fillStyle = '#cbd5e1';
        ctx.font = '400 17px Inter, sans-serif';
        const words = String(step.detail || '').split(' ');
        let line = '';
        let ly = y + 124;
        for (const wd of words) {
          const next = (line ? line + ' ' : '') + wd;
          if (next.length > 22) {
            ctx.fillText(line, x + 20, ly);
            line = wd;
            ly += 24;
            if (ly > y + 215) break;
          } else {
            line = next;
          }
        }
        if (line && ly <= y + 215) ctx.fillText(line, x + 20, ly);
      });
    }

    // Animated progress bar at bottom of visual stage
    ctx.fillStyle = 'rgba(255,255,255,0.12)';
    ctx.fillRect(60, h - 135, w - 120, 8);
    ctx.fillStyle = '#f5c65d';
    ctx.fillRect(60, h - 135, (w - 120) * progress, 8);
  }

  function renderPreviewFrame() {
    const total = getPreviewDuration();
    if ($('eePreviewScrubber')) {
      $('eePreviewScrubber').max = String(total);
      $('eePreviewScrubber').value = String(Math.min(total, playheadTime));
    }
    if ($('eeTimecodeLabel')) {
      $('eeTimecodeLabel').textContent = `${formatTime(playheadTime)} / ${formatTime(total)}`;
    }
    updateTimelinePlayhead();

    const { scene, localTime } = resolveSceneAtTime(playheadTime);
    if (!scene) return;

    // Header badge + callout
    if ($('eePreviewHeaderPill')) {
      $('eePreviewHeaderPill').textContent = `${state.project.title || 'Lesson'} | SCENE ${scene.scene_number}`;
    }
    const calloutEl = $('eePreviewCallout');
    if (calloutEl) {
      if (scene.callout) {
        calloutEl.textContent = scene.callout;
        calloutEl.classList.remove('d-none');
      } else {
        calloutEl.classList.add('d-none');
      }
    }

    // Transition effect near boundaries
    const stage = $('eePreviewStage');
    const tDur = Math.min(1.0, Number(scene.transition_duration || 0.5));
    let opacity = 1;
    let tx = 0;
    if (scene.transition_type !== 'cut' && tDur > 0) {
      if (localTime < tDur) {
        const ratio = localTime / tDur;
        opacity = ratio;
        if (scene.transition_type === 'slide') tx = (1 - ratio) * 28;
      } else if (scene.duration_seconds - localTime < tDur * 0.5) {
        opacity = Math.max(0.25, (scene.duration_seconds - localTime) / (tDur * 0.5));
      }
    }

    const canvasEl = $('eePreviewCanvas');
    const imgEl = $('eePreviewImg');
    const vidEl = $('eePreviewVideo');
    const asset = scene.active_asset;

    [canvasEl, imgEl, vidEl].forEach((el) => {
      if (el) {
        el.style.opacity = String(opacity);
        el.style.transform = tx ? `translateX(${tx}px)` : '';
      }
    });

    if (asset && asset.asset_kind === 'video' && asset.source_type !== 'generated_demo') {
      canvasEl.classList.add('d-none');
      imgEl.classList.add('d-none');
      vidEl.classList.remove('d-none');
      if (activeVideoSceneUid !== scene.scene_uid || vidEl.getAttribute('src') !== asset.url) {
        activeVideoSceneUid = scene.scene_uid;
        vidEl.src = asset.url;
        vidEl.loop = true;
      }
      if (Math.abs((vidEl.currentTime || 0) - (localTime % Math.max(2, vidEl.duration || scene.duration_seconds))) > 0.6) {
        try { vidEl.currentTime = localTime % Math.max(2, vidEl.duration || scene.duration_seconds); } catch (_) {}
      }
      if (isPlaying && vidEl.paused) vidEl.play().catch(() => {});
      if (!isPlaying && !vidEl.paused) vidEl.pause();
    } else if (asset && asset.asset_kind === 'image') {
      canvasEl.classList.add('d-none');
      vidEl.classList.add('d-none');
      if (!vidEl.paused) vidEl.pause();
      imgEl.classList.remove('d-none');
      if (imgEl.getAttribute('src') !== asset.url) imgEl.src = asset.url;
    } else {
      imgEl.classList.add('d-none');
      vidEl.classList.add('d-none');
      if (!vidEl.paused) vidEl.pause();
      canvasEl.classList.remove('d-none');
      drawDemoCanvas(scene, localTime);
    }

    // Overlay layer
    const ovBox = $('eePreviewOverlayBox');
    const ovImg = $('eePreviewOverlayImg');
    const ovVid = $('eePreviewOverlayVideo');
    if (scene.overlay_asset && ovBox) {
      ovBox.classList.remove('d-none');
      if (scene.overlay_asset.asset_kind === 'video') {
        ovImg.classList.add('d-none');
        ovVid.classList.remove('d-none');
        if (ovVid.getAttribute('src') !== scene.overlay_asset.url) ovVid.src = scene.overlay_asset.url;
        if (isPlaying && ovVid.paused) ovVid.play().catch(() => {});
        if (!isPlaying && !ovVid.paused) ovVid.pause();
      } else {
        ovVid.classList.add('d-none');
        ovImg.classList.remove('d-none');
        if (ovImg.getAttribute('src') !== scene.overlay_asset.url) ovImg.src = scene.overlay_asset.url;
      }
    } else if (ovBox) {
      ovBox.classList.add('d-none');
    }

    // Synchronized Subtitles
    const subEl = $('eePreviewSubtitle');
    if (subEl) {
      const cues = (scene.subtitles || []).filter((c) => c.lang === previewLang);
      const activeCues = cues.length ? cues : (scene.subtitles || []);
      const match = activeCues.find((c) => localTime >= Number(c.start || 0) && localTime <= Number(c.end || 0));
      if (match && match.text) {
        subEl.textContent = match.text;
        subEl.classList.remove('d-none');
      } else {
        subEl.classList.add('d-none');
      }
    }

    // Synchronized Audio (Narration + Background Music)
    syncAudioPlayback(scene, localTime);
  }

  function syncAudioPlayback(scene, localTime) {
    const narEl = $('eeNarrationAudio');
    const musEl = $('eeMusicAudio');
    const music = (state.timeline && state.timeline.music) || {};
    const narUrl = previewLang === 'pcm' ? (scene.narration_pcm_url || scene.narration_en_url) : (scene.narration_en_url || scene.narration_pcm_url);
    const offset = Number(scene.audio_offset_seconds || 0);

    let narrationActive = false;
    if (narEl) {
      if (narUrl && localTime >= offset) {
        if (activeAudioSceneUid !== scene.scene_uid || narEl.getAttribute('src') !== narUrl) {
          activeAudioSceneUid = scene.scene_uid;
          narEl.src = narUrl;
        }
        const targetAudioTime = Math.max(0, localTime - offset);
        if (Math.abs((narEl.currentTime || 0) - targetAudioTime) > 0.5) {
          try { narEl.currentTime = targetAudioTime; } catch (_) {}
        }
        if (isPlaying && (!narEl.duration || targetAudioTime < narEl.duration)) {
          narEl.play().catch(() => {});
          narrationActive = true;
        } else {
          narEl.pause();
        }
      } else {
        narEl.pause();
      }
    }

    if (musEl) {
      if (music.url && isPlaying) {
        if (musEl.getAttribute('src') !== music.url) musEl.src = music.url;
        const baseVol = Math.max(0, Math.min(1, Number(music.volume ?? 0.15)));
        musEl.volume = (music.duck_under_narration !== false && narrationActive) ? baseVol * 0.45 : baseVol;
        musEl.play().catch(() => {});
      } else {
        musEl.pause();
      }
    }
  }

  function startPlayback() {
    isPlaying = true;
    lastTickTs = performance.now();
    if ($('eePlayPauseBtn')) $('eePlayPauseBtn').innerHTML = '<i class="fa-solid fa-pause me-1"></i>Pause';

    const tick = (now) => {
      if (!isPlaying) return;
      const dt = Math.min(0.25, (now - lastTickTs) / 1000);
      lastTickTs = now;
      playheadTime += dt;
      const maxDur = getPreviewDuration();
      if (playheadTime >= maxDur) {
        playheadTime = maxDur;
        renderPreviewFrame();
        pausePlayback();
        return;
      }
      renderPreviewFrame();
      rafId = requestAnimationFrame(tick);
    };
    if (rafId) cancelAnimationFrame(rafId);
    rafId = requestAnimationFrame(tick);
  }

  function pausePlayback() {
    isPlaying = false;
    if (rafId) cancelAnimationFrame(rafId);
    if ($('eePlayPauseBtn')) $('eePlayPauseBtn').innerHTML = '<i class="fa-solid fa-play me-1"></i>Play';
    $('eeNarrationAudio')?.pause();
    $('eeMusicAudio')?.pause();
    $('eePreviewVideo')?.pause();
    $('eePreviewOverlayVideo')?.pause();
  }

  function setPreviewMode(mode) {
    previewMode = mode === 'full' ? 'full' : 'scene';
    $('eeModeSceneBtn')?.classList.toggle('active', previewMode === 'scene');
    $('eeModeFullBtn')?.classList.toggle('active', previewMode === 'full');
    playheadTime = 0;
    renderPreviewFrame();
  }

  function selectScene(sceneUid, opts = {}) {
    selectedSceneUid = sceneUid;
    if (opts.jumpPlayhead) {
      const sc = getSelectedScene();
      playheadTime = previewMode === 'full' && sc ? sc.timeline_start : 0;
    }
    renderStoryboard();
    renderInspector();
    renderTimeline();
    renderPreviewFrame();
  }

  function activateInspectorTab(tabName) {
    document.querySelectorAll('.ee-tab-btn').forEach((b) => {
      b.classList.toggle('is-active', b.dataset.tab === tabName);
    });
    const map = {
      scene: 'eeTabScene',
      script: 'eeTabScript',
      subtitles: 'eeTabSubtitles',
      music: 'eeTabMusic',
      versions: 'eeTabVersions',
    };
    Object.entries(map).forEach(([k, id]) => {
      $(id)?.classList.toggle('d-none', k !== tabName);
    });
  }

  // Server Mutations (Scene CRUD, Voiceover, Media, Versions, Approval, Produce)
  async function addScene() {
    const { resp, data } = await apiJson(`${baseUrl}/scenes`, {
      method: 'POST',
      body: { after_scene_id: getSelectedScene()?.id || null },
    });
    if (resp.ok && data.ok) {
      applyServerState(data);
      const newest = state.scenes[state.scenes.length - 1];
      if (newest) selectScene(newest.scene_uid);
    }
  }

  async function duplicateScene(sceneId) {
    const { resp, data } = await apiJson(`${baseUrl}/scenes/${sceneId}/duplicate`, { method: 'POST' });
    if (resp.ok && data.ok) applyServerState(data, { preserveSelectedUid: selectedSceneUid });
  }

  async function deleteScene(sceneId) {
    if ((state.scenes || []).length <= 1) return;
    if (!window.confirm('Delete this scene from the project?')) return;
    const { resp, data } = await apiJson(`${baseUrl}/scenes/${sceneId}`, { method: 'DELETE' });
    if (resp.ok && data.ok) applyServerState(data);
  }

  async function moveSceneBy(sceneId, delta) {
    const ids = (state.scenes || []).map((s) => s.id);
    const idx = ids.indexOf(sceneId);
    const nextIdx = idx + delta;
    if (idx < 0 || nextIdx < 0 || nextIdx >= ids.length) return;
    [ids[idx], ids[nextIdx]] = [ids[nextIdx], ids[idx]];
    const { resp, data } = await apiJson(`${baseUrl}/scenes/reorder`, {
      method: 'POST',
      body: { scene_ids: ids },
    });
    if (resp.ok && data.ok) applyServerState(data, { preserveSelectedUid: selectedSceneUid });
  }

  async function reorderToTarget(draggedId, targetId) {
    const ids = (state.scenes || []).map((s) => s.id);
    const from = ids.indexOf(draggedId);
    const to = ids.indexOf(targetId);
    if (from < 0 || to < 0) return;
    ids.splice(from, 1);
    ids.splice(to, 0, draggedId);
    const { resp, data } = await apiJson(`${baseUrl}/scenes/reorder`, {
      method: 'POST',
      body: { scene_ids: ids },
    });
    if (resp.ok && data.ok) applyServerState(data, { preserveSelectedUid: selectedSceneUid });
  }

  async function regenerateVoiceover(lang) {
    const sc = getSelectedScene();
    if (!sc) return;
    if (dirty) await persistSave('autosave');
    const btn = lang === 'pcm' ? $('eeRegenVoPcmBtn') : $('eeRegenVoEnBtn');
    const orig = btn.innerHTML;
    btn.disabled = true;
    btn.innerHTML = '<i class="fa-solid fa-spinner fa-spin me-1"></i>Synthesizing...';
    try {
      const { resp, data } = await apiJson(`${baseUrl}/scenes/${sc.id}/voiceover`, {
        method: 'POST',
        body: { lang, voice_id: sc.voice_id || state.project.voice_id, sync_duration: true, sync_subtitles: true },
      });
      if (!resp.ok || !data.ok) throw new Error(data.error || 'Voice synthesis failed.');
      applyServerState(data.state, { preserveSelectedUid: sc.scene_uid });
      showBanner(`Synthesized ${lang.toUpperCase()} audio for Scene ${sc.scene_number} (${data.duration}s) — 0 credits used.`, 'success');
    } catch (err) {
      showBanner(esc(err.message), 'danger');
    } finally {
      btn.disabled = false;
      btn.innerHTML = orig;
    }
  }

  // Media Replacement Modal
  let bsMediaModal = null;
  function openMediaModal(target = 'main') {
    mediaModalTarget = target;
    const modalEl = $('eeMediaModal');
    if (!modalEl) return;
    if (!bsMediaModal && window.bootstrap) {
      bsMediaModal = new window.bootstrap.Modal(modalEl);
    }
    const sc = getSelectedScene();
    if ($('eeMediaModalLabel')) {
      $('eeMediaModalLabel').textContent = target === 'overlay'
        ? `Set Overlay Asset · Scene ${sc ? sc.scene_number : ''}`
        : `Replace Visual · Scene ${sc ? sc.scene_number : ''}`;
    }
    if ($('eeGenPrompt') && sc) {
      $('eeGenPrompt').value = sc.visual_direction || sc.description || sc.title || '';
    }
    if ($('eeStockQuery') && sc) {
      $('eeStockQuery').value = (sc.title || '').slice(0, 80);
    }
    $('eeMediaModalStatus').textContent = '';
    loadExistingMediaGrid();
    updateGenCostDisplay();
    bsMediaModal?.show();
  }

  async function loadExistingMediaGrid() {
    const grid = $('eeExistingMediaGrid');
    if (!grid) return;
    grid.innerHTML = '<div class="col-12 small text-muted">Loading existing assets...</div>';
    const { resp, data } = await apiJson(`${baseUrl}/media`);
    if (!resp.ok || !data.ok) {
      grid.innerHTML = '<div class="col-12 small text-danger">Could not load media library.</div>';
      return;
    }
    const items = [
      ...(data.project_assets || []).filter((a) => a.asset_kind !== 'audio').map((a) => ({ ...a, _group: 'This Project (0 cr)' })),
      ...(data.library_assets || []).map((a) => ({ ...a, _group: 'Your Afrigen Library (0 cr)' })),
    ];
    if (!items.length) {
      grid.innerHTML = '<div class="col-12 small text-muted">No reusable assets yet. Upload media or search free stock.</div>';
      return;
    }
    grid.innerHTML = items.map((item, i) => `
      <div class="col-6 col-md-4">
        <div class="p-2 rounded border h-100 d-flex flex-column justify-content-between" style="border-color:var(--ee-border)!important;background:var(--ee-surface);">
          <div>
            <div class="ratio ratio-16x9 mb-2 bg-black rounded overflow-hidden">
              ${item.asset_kind === 'video' && item.source_type !== 'generated_demo'
                ? `<video src="${esc(item.url)}" muted preload="metadata"></video>`
                : `<img src="${esc(item.thumbnail_url || item.url)}" alt="${esc(item.title)}" style="object-fit:cover;">`}
            </div>
            <div class="small fw-semibold text-truncate">${esc(item.title)}</div>
            <div class="text-muted" style="font-size:.7rem;">${esc(item._group)} · ${item.is_ai_generated ? 'AI' : (item.is_ai_generated ? 'AI video' : 'Library media')}</div>
          </div>
          <button type="button" class="btn btn-sm btn-outline-warning mt-2 ee-pick-existing" data-idx="${i}">Use Asset (Free)</button>
        </div>
      </div>
    `).join('');
    grid.querySelectorAll('.ee-pick-existing').forEach((btn) => {
      btn.addEventListener('click', async () => {
        const picked = items[Number(btn.dataset.idx)];
        const sc = getSelectedScene();
        if (!sc || !picked) return;
        const body = picked.id
          ? { asset_id: picked.id, target: mediaModalTarget }
          : { url: picked.url, thumbnail_url: picked.thumbnail_url, asset_kind: picked.asset_kind, source_type: 'existing_library', title: picked.title, is_ai_generated: true, target: mediaModalTarget };
        const { resp: r2, data: d2 } = await apiJson(`${baseUrl}/scenes/${sc.id}/media/select`, { method: 'POST', body });
        if (r2.ok && d2.ok) {
          applyServerState(d2, { preserveSelectedUid: sc.scene_uid });
          bsMediaModal?.hide();
        } else {
          $('eeMediaModalStatus').innerHTML = `<span class="text-danger">${esc(d2.error || 'Could not attach asset.')}</span>`;
        }
      });
    });
  }

  async function searchStockMedia() {
    const q = ($('eeStockQuery')?.value || '').trim();
    const type = $('eeStockType')?.value || 'all';
    const grid = $('eeStockResultsGrid');
    if (!q || !grid) return;
    grid.innerHTML = '<div class="col-12 small text-muted">Searching licensed educational archives...</div>';
    const { resp, data } = await apiJson(`${baseUrl}/media?q=${encodeURIComponent(q)}&type=${encodeURIComponent(type)}`);
    if (!resp.ok || !data.ok) {
      grid.innerHTML = `<div class="col-12 small text-danger">${esc(data.error || 'Search failed.')}</div>`;
      return;
    }
    const results = data.stock_results || [];
    if (!results.length) {
      grid.innerHTML = `<div class="col-12 small text-muted">${esc(data.stock_error || 'No matching free stock results found.')}</div>`;
      return;
    }
    grid.innerHTML = results.map((item, i) => `
      <div class="col-6 col-md-4">
        <div class="p-2 rounded border h-100 d-flex flex-column justify-content-between" style="border-color:var(--ee-border)!important;background:var(--ee-surface);">
          <div>
            <div class="ratio ratio-16x9 mb-2 bg-black rounded overflow-hidden">
              ${item.media_type === 'video' && !item.preview_url
                ? `<video src="${esc(item.download_url)}" muted preload="metadata"></video>`
                : `<img src="${esc(item.preview_url || item.download_url)}" alt="${esc(item.title)}" style="object-fit:cover;">`}
            </div>
            <div class="small fw-semibold text-truncate">${esc(item.title)}</div>
            <div class="text-muted" style="font-size:.7rem;">${'Library media'} · ${esc(item.license || 'Licensed')} · 0 cr</div>
          </div>
          <button type="button" class="btn btn-sm btn-outline-warning mt-2 ee-pick-stock" data-idx="${i}">Use Stock (Free)</button>
        </div>
      </div>
    `).join('');
    grid.querySelectorAll('.ee-pick-stock').forEach((btn) => {
      btn.addEventListener('click', async () => {
        const item = results[Number(btn.dataset.idx)];
        const sc = getSelectedScene();
        if (!sc || !item) return;
        const { resp: r2, data: d2 } = await apiJson(`${baseUrl}/scenes/${sc.id}/media/select`, {
          method: 'POST',
          body: {
            url: item.download_url,
            thumbnail_url: item.preview_url || item.download_url,
            asset_kind: item.media_type === 'video' ? 'video' : 'image',
            source_type: 'stock_search',
            provider: item.source,
            title: item.title,
            attribution: {
              source: item.source,
              creator: item.creator,
              license: item.license,
              license_url: item.license_url,
              source_page: item.source_page,
            },
            target: mediaModalTarget,
          },
        });
        if (r2.ok && d2.ok) {
          applyServerState(d2, { preserveSelectedUid: sc.scene_uid });
          bsMediaModal?.hide();
        } else {
          $('eeMediaModalStatus').innerHTML = `<span class="text-danger">${esc(d2.error || 'Could not attach stock asset.')}</span>`;
        }
      });
    });
  }

  function updateGenCostDisplay() {
    const val = $('eeGenKind')?.value || 'demo';
    const box = $('eeGenCostConfirmBox');
    const label = $('eeGenCostLabel');
    const cb = $('eeGenConfirmCheckbox');
    if (!box) return;
    if (cb) cb.checked = false;
    if (val === 'demo') {
      box.classList.add('d-none');
    } else {
      const cost = val === 'ai_image' ? 2 : val === 'ai_video_10' ? 20 : 10;
      label.textContent = `Paid AI generation requires ${cost} credits from your balance.`;
      box.classList.remove('d-none');
    }
  }

  async function submitReplacementGeneration() {
    const sc = getSelectedScene();
    if (!sc) return;
    const rawKind = $('eeGenKind')?.value || 'demo';
    const kind = rawKind.startsWith('ai_video') ? 'ai_video' : rawKind;
    const duration = rawKind === 'ai_video_10' ? '10' : '5';
    const prompt = ($('eeGenPrompt')?.value || '').trim();
    const isPaid = kind !== 'demo';
    const confirmed = Boolean($('eeGenConfirmCheckbox')?.checked);
    if (isPaid && !confirmed) {
      $('eeMediaModalStatus').innerHTML = '<span class="text-warning">Please confirm the credit cost checkbox before generating.</span>';
      return;
    }
    const btn = $('eeGenSubmitBtn');
    btn.disabled = true;
    $('eeMediaModalStatus').innerHTML = '<span class="text-info">Generating replacement asset...</span>';
    try {
      const idemKey = `gen-${projectId}-${sc.id}-${Date.now()}-${Math.random().toString(36).slice(2, 8)}`;
      const { resp, data } = await apiJson(`${baseUrl}/scenes/${sc.id}/media/generate`, {
        method: 'POST',
        body: { kind, duration, prompt, confirm_credit_cost: confirmed, idempotency_key: idemKey },
      });
      if (!resp.ok || !data.ok) throw new Error(data.error || 'Generation failed.');
      applyServerState(data.state, { preserveSelectedUid: sc.scene_uid });
      bsMediaModal?.hide();
    } catch (err) {
      $('eeMediaModalStatus').innerHTML = `<span class="text-danger">${esc(err.message)}</span>`;
    } finally {
      btn.disabled = false;
    }
  }

  async function restoreVersion(versionId) {
    if (!window.confirm('Restore this version? A new version checkpoint will be created without deleting your history.')) return;
    const { resp, data } = await apiJson(`${baseUrl}/versions/${versionId}/restore`, { method: 'POST' });
    if (resp.ok && data.ok) {
      applyServerState(data);
      dirty = false;
      setSavePill('saved', `Restored -> v${data.project.current_version_number}`);
      showBanner(`Restored earlier snapshot as v${data.project.current_version_number}. Review and approve when ready to produce.`, 'success');
    } else {
      showBanner(esc(data.error || 'Could not restore version.'), 'danger');
    }
  }

  async function approveProject() {
    if (dirty) await persistSave('manual');
    const { resp, data } = await apiJson(`${baseUrl}/approve`, { method: 'POST' });
    if (resp.ok && data.ok) {
      applyServerState(data, { preserveSelectedUid: selectedSceneUid });
      dirty = false;
      setSavePill('saved', `Approved v${data.project.current_version_number}`);
      showBanner(`Project approved (v${data.project.current_version_number}, ${data.project.total_duration_seconds}s). Click "Produce Final Video" to render.`, 'success');
    } else {
      showBanner(esc(data.error || 'Project validation failed.'), 'danger');
    }
  }

  async function produceFinalVideo() {
    const p = state.project || {};
    if (p.status !== 'approved') {
      showBanner('Please click Approve before producing the final video.', 'danger');
      return;
    }
    const quote = state.production_cost_estimate || {};
    const falLines = (quote.fal_scenes || []).map((scene) => `Scene ${scene.scene_number}: AI video (${scene.duration_seconds}s) — ${scene.credits} credits`);
    const freeLines = (quote.free_scenes || []).map((scene) => `Scene ${scene.scene_number}: Free media — 0 credits`);
    const breakdown = [...falLines, ...freeLines, `AI video subtotal: ${quote.fal_credits || 0} credits`, `Video finishing: ${quote.finishing_fee ?? 5} credits`, `TOTAL: ${quote.total_credits ?? state.credit_estimate ?? 5} credits`].join('\n');
    const approvedCost = Number(quote.total_credits ?? state.credit_estimate ?? 5);
    if (!window.confirm(`Review the exact video production cost before continuing:\n\n${breakdown}\n\nProduction starts only after you approve this estimate. Continue?`)) return;
    const btn = $('eeProduceBtn');
    btn.disabled = true;
    const idemKey = `edu-prod-${projectId}-v${p.approved_version_id || p.current_version_number}-${Date.now()}`;
    showBanner('<i class="fa-solid fa-spinner fa-spin me-2"></i>Submitting approved project to 1080p production queue...', 'info');
    try {
      const { resp, data } = await apiJson(`${baseUrl}/produce`, {
        method: 'POST',
        body: { idempotency_key: idemKey, approved_credit_cost: approvedCost },
      });
      if (!resp.ok || !data.ok) throw new Error(data.error || 'Could not queue production.');
      if (data.edu_job_id) pollProductionJob(data.edu_job_id);
    } catch (err) {
      showBanner(esc(err.message), 'danger');
      btn.disabled = false;
    }
  }

  function pollProductionJob(eduJobId) {
    if (activeRenderPollTimer) clearInterval(activeRenderPollTimer);
    const poll = async () => {
      try {
        const { resp, data } = await apiJson(`${baseUrl}/jobs/${eduJobId}/status`);
        if (!resp.ok || !data.ok) return;
        if (data.status === 'ready') {
          clearInterval(activeRenderPollTimer);
          const links = Object.entries(data.outputs || {})
            .filter(([, url]) => Boolean(url))
            .map(([lang, url]) => `
              <a class="btn btn-sm btn-outline-warning" href="${esc(url)}" target="_blank" rel="noopener noreferrer">Preview ${esc(lang.toUpperCase())}</a>
              <a class="btn btn-sm btn-warning text-dark fw-bold" href="/movie-studio/script-studio/jobs/${data.user_content_id}/download/${encodeURIComponent(lang)}">Download ${esc(lang.toUpperCase())}</a>
            `).join(' ');
          showBanner(`<div><strong>Final 1080p Video Ready!</strong></div><div class="d-flex flex-wrap gap-2">${links}</div>`, 'success');
          if (state.project) { state.project.status = 'ready'; renderHeader(); }
        } else if (data.status === 'failed') {
          clearInterval(activeRenderPollTimer);
          showBanner(`Final render failed: ${esc(data.error || 'Unknown error')}`, 'danger');
          if (state.project) { state.project.status = 'failed'; renderHeader(); }
        } else {
          showBanner(`<i class="fa-solid fa-spinner fa-spin me-2"></i>Rendering approved video: ${esc(data.stage || data.status)} (${Number(data.progress || 0)}%)`, 'info');
        }
      } catch (_) {}
    };
    poll();
    activeRenderPollTimer = setInterval(poll, 4000);
  }

  // Mobile responsive workspace pane switching
  function applyMobilePaneVisibility() {
    const isMobile = window.innerWidth < 768;
    const sb = $('eeStoryboardPanel');
    const ins = $('eeInspectorPanel');
    const tl = $('eeTimelinePanel');
    if (!isMobile) {
      sb?.classList.remove('ee-mobile-hide');
      ins?.classList.remove('ee-mobile-hide');
      tl?.classList.remove('ee-mobile-hide');
      return;
    }
    sb?.classList.toggle('ee-mobile-hide', currentMobilePane !== 'storyboard');
    tl?.classList.toggle('ee-mobile-hide', currentMobilePane !== 'timeline');
    const showInspector = ['script', 'subtitles', 'versions'].includes(currentMobilePane);
    ins?.classList.toggle('ee-mobile-hide', !showInspector);
    if (showInspector) activateInspectorTab(currentMobilePane);
  }

  function bindEvents() {
    $('eeProjectTitle')?.addEventListener('input', (e) => {
      state.project.title = e.target.value;
      markDirty();
    });
    $('eeProjectCourse')?.addEventListener('input', (e) => {
      state.project.course = e.target.value;
      markDirty();
    });
    $('eeProjectSop')?.addEventListener('input', (e) => {
      state.project.sop_text = e.target.value;
      markDirty();
    });
    $('eeProjectLangMode')?.addEventListener('change', (e) => {
      state.project.language_mode = e.target.value;
      markDirty();
    });
    $('eeProjectVoice')?.addEventListener('change', (e) => {
      state.project.voice_id = e.target.value;
      markDirty();
    });

    // Scene field bindings
    $('eeSceneTitle')?.addEventListener('input', (e) => {
      const sc = getSelectedScene();
      if (!sc) return;
      sc.title = e.target.value;
      renderStoryboard();
      renderTimeline();
      markDirty();
    });
    $('eeSceneDescription')?.addEventListener('input', (e) => {
      const sc = getSelectedScene();
      if (!sc) return;
      sc.description = e.target.value;
      sc.visual_direction = e.target.value;
      markDirty();
    });
    $('eeSceneCallout')?.addEventListener('input', (e) => {
      const sc = getSelectedScene();
      if (!sc) return;
      sc.callout = e.target.value;
      renderPreviewFrame();
      markDirty();
    });
    $('eeSceneDuration')?.addEventListener('input', (e) => {
      const sc = getSelectedScene();
      if (!sc) return;
      sc.duration_seconds = Math.max(2, Math.min(600, Number(e.target.value) || 8));
      recalcTimelineBounds();
      renderHeader();
      renderStoryboard();
      renderTimeline();
      markDirty();
    });
    $('eeSceneTransition')?.addEventListener('change', (e) => {
      const sc = getSelectedScene();
      if (!sc) return;
      sc.transition_type = e.target.value;
      renderStoryboard();
      renderTimeline();
      markDirty();
    });
    $('eeSceneTransitionDur')?.addEventListener('input', (e) => {
      const sc = getSelectedScene();
      if (!sc) return;
      sc.transition_duration = Math.max(0, Math.min(2, Number(e.target.value) || 0));
      markDirty();
    });
    $('eeSceneVoEn')?.addEventListener('input', (e) => {
      const sc = getSelectedScene();
      if (!sc) return;
      sc.vo_en = e.target.value;
      renderStoryboard();
      markDirty();
    });
    $('eeSceneVoPcm')?.addEventListener('input', (e) => {
      const sc = getSelectedScene();
      if (!sc) return;
      sc.vo_pcm = e.target.value;
      renderStoryboard();
      markDirty();
    });
    $('eeSceneVoice')?.addEventListener('change', (e) => {
      const sc = getSelectedScene();
      if (!sc) return;
      sc.voice_id = e.target.value;
      markDirty();
    });
    $('eeSceneAudioOffset')?.addEventListener('input', (e) => {
      const sc = getSelectedScene();
      if (!sc) return;
      sc.audio_offset_seconds = Math.max(0, Number(e.target.value) || 0);
      renderTimeline();
      markDirty();
    });

    // Subtitles
    $('eeSyncSubsBtn')?.addEventListener('click', () => {
      const sc = getSelectedScene();
      if (!sc) return;
      const text = previewLang === 'pcm' ? (sc.vo_pcm || sc.vo_en) : (sc.vo_en || sc.vo_pcm);
      const words = (text || '').trim().split(/\s+/).filter(Boolean);
      const chunks = [];
      for (let i = 0; i < words.length; i += 8) chunks.push(words.slice(i, i + 8).join(' '));
      const usable = Math.max(1, sc.duration_seconds - 0.3);
      const step = chunks.length ? usable / chunks.length : usable;
      const kept = (sc.subtitles || []).filter((c) => c.lang !== previewLang);
      const synced = chunks.map((chunk, idx) => ({
        id: `${previewLang}_sync_${idx + 1}`,
        lang: previewLang,
        start: Math.round((0.15 + idx * step) * 100) / 100,
        end: Math.round((0.15 + (idx + 1) * step) * 100) / 100,
        text: chunk,
      }));
      sc.subtitles = [...kept, ...synced];
      sc.subtitle_status = sc.subtitles.length ? 'synced' : 'missing';
      renderSubtitleCues();
      renderStoryboard();
      renderTimeline();
      renderPreviewFrame();
      markDirty();
    });

    $('eeAddCueBtn')?.addEventListener('click', () => {
      const sc = getSelectedScene();
      if (!sc) return;
      sc.subtitles = sc.subtitles || [];
      sc.subtitles.push({
        id: `cue_${Date.now()}`,
        lang: previewLang,
        start: 0.2,
        end: Math.min(sc.duration_seconds, 3.0),
        text: 'New subtitle cue',
      });
      sc.subtitle_status = 'edited';
      renderSubtitleCues();
      renderTimeline();
      markDirty();
    });

    // Music upload & controls
    $('eeMusicFileInput')?.addEventListener('change', async (e) => {
      const file = e.target.files && e.target.files[0];
      if (!file) return;
      const fd = new FormData();
      fd.append('file', file);
      const { resp, data } = await apiJson(`${baseUrl}/media/music`, { method: 'POST', body: fd });
      if (resp.ok && data.ok) {
        applyServerState(data.state, { preserveSelectedUid: selectedSceneUid });
        showBanner('Background music uploaded (0 credits).', 'success');
      } else {
        showBanner(esc(data.error || 'Music upload failed.'), 'danger');
      }
      e.target.value = '';
    });

    $('eeMusicVolume')?.addEventListener('input', (e) => {
      state.timeline.music = state.timeline.music || {};
      state.timeline.music.volume = Number(e.target.value);
      renderTimeline();
      markDirty();
    });
    $('eeMusicStart')?.addEventListener('input', (e) => {
      state.timeline.music = state.timeline.music || {};
      state.timeline.music.start_time = Math.max(0, Number(e.target.value) || 0);
      renderTimeline();
      markDirty();
    });
    $('eeClearMusicBtn')?.addEventListener('click', () => {
      state.timeline.music = { url: '', title: '', volume: 0.15, start_time: 0, duck_under_narration: true };
      renderProjectSettingsAndMusic();
      renderTimeline();
      markDirty();
    });

    // Top bar & scene actions
    $('eeSaveManualBtn')?.addEventListener('click', () => persistSave('manual'));
    $('eeVersionsBtn')?.addEventListener('click', () => {
      currentMobilePane = 'versions';
      applyMobilePaneVisibility();
      activateInspectorTab('versions');
      $('eeInspectorPanel')?.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
    });
    $('eeApproveBtn')?.addEventListener('click', approveProject);
    $('eeProduceBtn')?.addEventListener('click', produceFinalVideo);
    $('eeAddSceneBtn')?.addEventListener('click', addScene);
    $('eeDupSceneBtn')?.addEventListener('click', () => {
      const sc = getSelectedScene();
      if (sc) duplicateScene(sc.id);
    });
    $('eeDelSceneBtn')?.addEventListener('click', () => {
      const sc = getSelectedScene();
      if (sc) deleteScene(sc.id);
    });
    $('eeRegenVoEnBtn')?.addEventListener('click', () => regenerateVoiceover('en'));
    $('eeRegenVoPcmBtn')?.addEventListener('click', () => regenerateVoiceover('pcm'));

    // Media modal triggers
    $('eeOpenMediaModalBtn')?.addEventListener('click', () => openMediaModal('main'));
    $('eeOpenOverlayModalBtn')?.addEventListener('click', () => openMediaModal('overlay'));
    $('eeClearOverlayBtn')?.addEventListener('click', () => {
      const sc = getSelectedScene();
      if (!sc) return;
      sc.overlay_asset_id = null;
      sc.overlay_asset = null;
      renderInspector();
      renderTimeline();
      renderPreviewFrame();
      markDirty();
    });

    document.querySelectorAll('[data-media-tab]').forEach((btn) => {
      btn.addEventListener('click', () => {
        document.querySelectorAll('[data-media-tab]').forEach((b) => b.classList.remove('active'));
        btn.classList.add('active');
        const tab = btn.dataset.mediaTab;
        const map = { existing: 'eeMediaPaneExisting', upload: 'eeMediaPaneUpload', stock: 'eeMediaPaneStock', generate: 'eeMediaPaneGenerate' };
        Object.entries(map).forEach(([k, id]) => $(id)?.classList.toggle('d-none', k !== tab));
      });
    });

    $('eeMediaUploadBtn')?.addEventListener('click', async () => {
      const sc = getSelectedScene();
      const input = $('eeMediaUploadInput');
      if (!sc || !input?.files?.[0]) return;
      const fd = new FormData();
      fd.append('file', input.files[0]);
      fd.append('target', mediaModalTarget);
      $('eeMediaModalStatus').innerHTML = '<span class="text-info">Uploading media...</span>';
      const { resp, data } = await apiJson(`${baseUrl}/scenes/${sc.id}/media/upload`, { method: 'POST', body: fd });
      if (resp.ok && data.ok) {
        applyServerState(data.state, { preserveSelectedUid: sc.scene_uid });
        bsMediaModal?.hide();
      } else {
        $('eeMediaModalStatus').innerHTML = `<span class="text-danger">${esc(data.error || 'Upload failed.')}</span>`;
      }
      input.value = '';
    });

    $('eeStockSearchBtn')?.addEventListener('click', searchStockMedia);
    $('eeGenKind')?.addEventListener('change', updateGenCostDisplay);
    $('eeGenSubmitBtn')?.addEventListener('click', submitReplacementGeneration);

    // Inspector tabs & Timeline zoom
    document.querySelectorAll('.ee-tab-btn').forEach((btn) => {
      btn.addEventListener('click', () => activateInspectorTab(btn.dataset.tab));
    });
    $('eeTimelineZoom')?.addEventListener('input', renderTimeline);

    // Preview controls
    $('eeModeSceneBtn')?.addEventListener('click', () => setPreviewMode('scene'));
    $('eeModeFullBtn')?.addEventListener('click', () => setPreviewMode('full'));
    $('eePlayPauseBtn')?.addEventListener('click', () => (isPlaying ? pausePlayback() : startPlayback()));
    $('eeRestartBtn')?.addEventListener('click', () => {
      playheadTime = 0;
      renderPreviewFrame();
    });
    $('eePreviewScrubber')?.addEventListener('input', (e) => {
      playheadTime = Number(e.target.value) || 0;
      renderPreviewFrame();
    });
    $('eePreviewLangSelect')?.addEventListener('change', (e) => {
      previewLang = e.target.value;
      renderStoryboard();
      renderTimeline();
      renderPreviewFrame();
    });
    $('eeFullscreenPreviewBtn')?.addEventListener('click', () => {
      const stage = $('eePreviewStage');
      if (stage && stage.requestFullscreen) {
        if (!document.fullscreenElement) stage.requestFullscreen().catch(() => {});
        else document.exitFullscreen().catch(() => {});
      }
    });

    // Mobile nav
    document.querySelectorAll('.ee-mobile-nav-btn').forEach((btn) => {
      btn.addEventListener('click', () => {
        document.querySelectorAll('.ee-mobile-nav-btn').forEach((b) => b.classList.remove('is-active'));
        btn.classList.add('is-active');
        currentMobilePane = btn.dataset.mobilePane;
        applyMobilePaneVisibility();
      });
    });
    window.addEventListener('resize', applyMobilePaneVisibility);
  }

  function renderAll() {
    renderHeader();
    renderStoryboard();
    renderInspector();
    renderTimeline();
    renderPreviewFrame();
  }

  bindEvents();
  if ($('eePreviewLangSelect')) $('eePreviewLangSelect').value = previewLang;
  applyMobilePaneVisibility();
  renderAll();

  // Resume active production polling if a job is currently queued/processing
  const activeJob = (state.production_jobs || []).find((j) => ['queued', 'processing'].includes(j.status));
  if (activeJob) {
    pollProductionJob(activeJob.id);
  }
})();
