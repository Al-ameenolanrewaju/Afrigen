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
    const breakdown = [
      `Selected duration: ${quote.duration_minutes || p.target_duration_minutes || 1} minute(s)`,
      `Rate: ${quote.rate_per_minute || 10} credits per minute`,
      `Final video production: ${quote.production_credits ?? quote.total_credits ?? state.credit_estimate ?? 10} credits`,
      `Completion fee: included`,
      `TOTAL: ${quote.total_credits ?? state.credit_estimate ?? 10} credits`,
    ].join('\\n');
    const approvedCost = Number(quote.total_credits ?? state.credit_estimate ?? 10);
    if (!window.confirm(`Review Educational Studio production cost before generation:\n\n${breakdown}\n\nGeneration starts only after you approve this estimate. Continue?`)) return;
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
