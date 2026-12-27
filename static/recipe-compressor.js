'use strict';

(() => {
  const $ = id => document.getElementById(id);
  const STORAGE_KEY = 'recipeCompressor.job';
  const POLL_MS = 1200;
  const RECIPE_BUDGET_S = 180;

  const STATUS_LABELS = {
    analyzing: '분석 중',
    rechecking: '참고 대조 중',
    ready: '검토 준비 완료',
    exporting: '클립 추출 중',
    exported: '내보내기 완료',
    cancelled: '취소됨',
    error: '오류 확인 필요',
    interrupted: '중단됨',
  };

  const HOOK_KINDS = {
    tasting_reaction: '맛 평가·감탄',
    emotion_curiosity: '호기심·감정',
    promise_recommendation: '추천·예고',
    manual: '직접 추가',
  };

  const RECIPE_KINDS = {
    ingredient: '재료·계량',
    prep: '손질·준비',
    cook: '조리',
    heat_time: '불·시간',
    tip: '핵심 팁',
    finish: '마무리',
    manual: '직접 추가',
  };

  const SUBTITLE_SOURCES = {
    youtube_manual_json3: 'YouTube 한국어 수동자막 (단어 타이밍)',
    youtube_auto_json3: 'YouTube 한국어 자동자막 (단어 타이밍)',
    youtube_manual_vtt: 'YouTube 한국어 수동자막 (VTT)',
    youtube_auto_vtt: 'YouTube 한국어 자동자막 (VTT)',
    youtube_manual_srt: 'YouTube 한국어 수동자막 (SRT)',
    youtube_auto_srt: 'YouTube 한국어 자동자막 (SRT)',
    local_asr: '로컬 음성 인식(ASR)',
  };

  let state = null;
  let pollTimer = null;
  let activeSegment = null;
  let mediaUrl = '';
  let hooksSignature = '';
  let recipesSignature = '';
  let resultsSignature = '';
  let refJobId = '';
  let refDirty = false;
  let titleDirty = false;
  let capcutMessage = '';
  let capcutIsError = false;
  let lastServerError = '';
  let savedDownloadDir = '';
  let lastSavedPath = '';
  let mutationQueue = Promise.resolve();
  let busyTransitioning = false;
  const timeDrafts = new Map();

  function el(tag, text, className) {
    const node = document.createElement(tag);
    if (text !== undefined) node.textContent = text;
    if (className) node.className = className;
    return node;
  }

  function formatTime(seconds) {
    const safe = Math.max(0, Number(seconds) || 0);
    const mins = Math.floor(safe / 60);
    const secs = (safe % 60).toFixed(1).padStart(4, '0');
    return `${String(mins).padStart(2, '0')}:${secs}`;
  }

  function formatTimeInput(seconds) {
    const safe = Math.max(0, Number(seconds) || 0);
    const totalTenths = Math.round(safe * 10);
    const tenths = totalTenths % 10;
    const totalSecs = Math.floor(totalTenths / 10);
    const hours = Math.floor(totalSecs / 3600);
    const mins = Math.floor((totalSecs % 3600) / 60);
    const secs = totalSecs % 60;
    const frac = tenths ? `.${tenths}` : '';
    if (hours > 0) {
      return `${hours}:${String(mins).padStart(2, '0')}:${String(secs).padStart(2, '0')}${frac}`;
    }
    return `${mins}:${String(secs).padStart(2, '0')}${frac}`;
  }

  function parseTimeInput(raw) {
    const text = String(raw ?? '').trim().replace(/：/g, ':');
    if (!text) return NaN;
    if (!text.includes(':')) {
      if (!/^\d+(?:\.\d+)?$/.test(text)) return NaN;
      const num = Number(text);
      return Number.isFinite(num) && num >= 0 ? num : NaN;
    }
    const parts = text.split(':');
    if (parts.length !== 2 && parts.length !== 3) return NaN;
    if (parts.length === 2) {
      if (!/^\d+$/.test(parts[0]) || !/^\d{1,2}(?:\.\d+)?$/.test(parts[1])) return NaN;
      const mins = Number(parts[0]);
      const secs = Number(parts[1]);
      if (!Number.isFinite(mins) || !Number.isFinite(secs) || secs >= 60) return NaN;
      return Math.round((mins * 60 + secs) * 1000) / 1000;
    }
    if (!/^\d+$/.test(parts[0]) || !/^\d{1,2}$/.test(parts[1]) || !/^\d{1,2}(?:\.\d+)?$/.test(parts[2])) {
      return NaN;
    }
    const hours = Number(parts[0]);
    const mins = Number(parts[1]);
    const secs = Number(parts[2]);
    if (!Number.isFinite(hours) || !Number.isFinite(mins) || !Number.isFinite(secs) || mins >= 60 || secs >= 60) {
      return NaN;
    }
    return Math.round((hours * 3600 + mins * 60 + secs) * 1000) / 1000;
  }

  function showError(err) {
    const box = $('rcError');
    box.textContent = err?.message || String(err);
    box.hidden = false;
  }

  function clearError() {
    $('rcError').hidden = true;
    $('rcError').textContent = '';
  }

  async function api(path, method = 'GET', data) {
    const opts = { method, headers: {} };
    if (data !== undefined) {
      opts.headers['Content-Type'] = 'application/json';
      opts.body = JSON.stringify(data);
    }
    const res = await fetch(`/api/recipe-compressor${path}`, opts);
    const body = await res.json().catch(() => ({ error: '서버 응답을 읽지 못했습니다.' }));
    if (!res.ok) throw new Error(body.error || `요청 실패 (${res.status})`);
    return body;
  }

  function action(fn) {
    return async event => {
      if (event && typeof event.preventDefault === 'function' && event.type === 'submit') {
        event.preventDefault();
      }
      clearError();
      try {
        await fn(event);
      } catch (err) {
        showError(err);
      }
    };
  }

  function draftKey(group, id) {
    return `${group}:${id}`;
  }

  function stopPolling() {
    clearTimeout(pollTimer);
    pollTimer = null;
  }

  function shouldKeepPolling(job) {
    if (!job) return false;
    if (job.busy) return true;
    if (!job.video_ready && !job.video_error && !['error', 'cancelled', 'interrupted'].includes(job.status)) {
      return true;
    }
    return false;
  }

  function schedulePoll(jobId) {
    stopPolling();
    pollTimer = setTimeout(async () => {
      if (!state || state.id !== jobId) return;
      try {
        const next = await api(`/jobs/${jobId}`);
        if (!state || state.id !== jobId) return;
        apply(next);
      } catch (err) {
        if (state && state.id === jobId) showError(err);
      }
    }, POLL_MS);
  }

  function resetPlayer() {
    const player = $('rcPlayer');
    mediaUrl = '';
    activeSegment = null;
    player.pause();
    player.removeAttribute('src');
    player.load();
    player.hidden = true;
    $('rcEmptyVideo').hidden = false;
    $('rcSegment').textContent = '';
    $('rcVideoState').textContent = '';
    $('rcMarkStart').disabled = true;
    $('rcMarkEnd').disabled = true;
  }

  function syncPlayer(job) {
    const player = $('rcPlayer');
    const emptyBox = $('rcEmptyVideo');
    if (job && job.video_ready) {
      const targetUrl = `/api/recipe-compressor/jobs/${job.id}/video`;
      if (mediaUrl !== targetUrl) {
        mediaUrl = targetUrl;
        player.src = targetUrl;
      }
      player.hidden = false;
      emptyBox.hidden = true;
      $('rcVideoState').textContent = '원본 영상 준비 완료';
      $('rcMarkStart').disabled = false;
      $('rcMarkEnd').disabled = false;
      return;
    }

    if (mediaUrl) {
      resetPlayer();
    } else {
      player.hidden = true;
      emptyBox.hidden = false;
      $('rcMarkStart').disabled = true;
      $('rcMarkEnd').disabled = true;
    }

    if (!job) {
      emptyBox.textContent = '분석을 시작하면 1080p 원본 영상이 준비되어 후보 구간을 바로 재생할 수 있습니다.';
      $('rcVideoState').textContent = '';
    } else if (job.video_error) {
      emptyBox.textContent = `원본 영상 다운로드 실패: ${job.video_error}`;
      $('rcVideoState').textContent = '영상 준비 실패';
    } else {
      emptyBox.textContent = '1080p 원본 영상을 백그라운드에서 다운로드 중입니다. 완료되면 미리보기가 자동으로 열립니다.';
      $('rcVideoState').textContent = '영상 다운로드 중…';
    }
  }

  function syncPlayButtons() {
    const player = $('rcPlayer');
    for (const btn of document.querySelectorAll('[data-rc-play-id]')) {
      const isPlaying = Boolean(
        activeSegment &&
        activeSegment.id === btn.dataset.rcPlayId &&
        activeSegment.group === btn.dataset.rcPlayGroup &&
        !player.paused,
      );
      btn.textContent = isPlaying ? '재생 멈춤' : '구간 재생';
      btn.setAttribute('aria-pressed', String(isPlaying));
    }
  }

  function playSegment(group, item) {
    const player = $('rcPlayer');
    if (!state || !state.video_ready || !mediaUrl) {
      showError(new Error('원본 영상이 아직 준비되지 않았습니다. 잠시 후 다시 시도해주세요.'));
      return;
    }
    if (
      activeSegment &&
      activeSegment.id === item.id &&
      activeSegment.group === group &&
      !player.paused
    ) {
      player.pause();
      activeSegment = null;
      syncPlayButtons();
      return;
    }
    activeSegment = { group, id: item.id, start: item.start, end: item.end };
    $('rcSegment').textContent = `${formatTime(item.start)} – ${formatTime(item.end)}`;
    player.currentTime = Math.max(0, item.start);
    player.play().catch(err => {
      if (activeSegment && activeSegment.id === item.id) activeSegment = null;
      syncPlayButtons();
      showError(err);
    });
    syncPlayButtons();
  }

  function getSelectedDuration(items) {
    let count = 0;
    let total = 0;
    for (const item of items || []) {
      if (item.selected) {
        count += 1;
        total += Math.max(0, (Number(item.end) || 0) - (Number(item.start) || 0));
      }
    }
    return { count, total };
  }

  function syncToggleAllButton(buttonId, items, busy) {
    const btn = $(buttonId);
    if (!btn) return;
    const hasItems = items.length > 0;
    const allSelected = hasItems && items.every(item => Boolean(item.selected));
    btn.disabled = !state || busy || !hasItems;
    btn.textContent = allSelected ? '전체 해제' : '전체 선택';
    btn.setAttribute('aria-pressed', String(allSelected));
  }

  function setSectionCollapsed(sectionId, bodyId, buttonId, collapsed) {
    const section = $(sectionId);
    const body = $(bodyId);
    const btn = $(buttonId);
    if (!section || !body || !btn) return;
    body.hidden = collapsed;
    section.classList.toggle('is-collapsed', collapsed);
    btn.setAttribute('aria-expanded', String(!collapsed));
    btn.textContent = collapsed ? '펼치기' : '접기';
  }

  function updateTotals() {
    const hooks = state?.hooks || [];
    const recipes = state?.recipes || [];
    const busy = Boolean(state?.busy);
    const hookStats = getSelectedDuration(hooks);
    const recipeStats = getSelectedDuration(recipes);

    $('rcHookTotal').textContent = `선택 ${hookStats.count}개 · ${formatTime(hookStats.total)}`;
    $('rcRecipeTotal').textContent = `선택 ${recipeStats.count}개 · ${formatTime(recipeStats.total)} / 03:00`;
    $('rcRecipeTotal').classList.toggle('is-over', recipeStats.total > RECIPE_BUDGET_S + 0.05);

    syncToggleAllButton('rcHookToggleAll', hooks, busy);
    syncToggleAllButton('rcRecipeToggleAll', recipes, busy);

    const totalSelected = hookStats.count + recipeStats.count;
    $('rcSubmitCount').textContent = `선택된 클립 ${totalSelected}개 (후킹 ${hookStats.count} · 레시피 ${recipeStats.count})`;
    $('rcSubmit').disabled = !state || state.busy || totalSelected === 0;
    $('rcSubmit').textContent =
      state && state.busy && state.status === 'exporting'
        ? '클립 및 캡컷 생성 중…'
        : '선택한 클립 추출 + 캡컷 생성';
  }

  function enqueueMutation(fn) {
    const task = mutationQueue.catch(() => {}).then(fn);
    mutationQueue = task;
    return task;
  }

  function parseDraftRange(draft) {
    const rawStart = String(draft?.start ?? '').trim();
    const rawEnd = String(draft?.end ?? '').trim();
    if (!rawStart || !rawEnd) {
      throw new Error('클립 시작·종료 시간을 모두 입력해주세요.');
    }
    const start = parseTimeInput(rawStart);
    const end = parseTimeInput(rawEnd);
    if (!Number.isFinite(start) || !Number.isFinite(end) || start < 0 || end <= start) {
      throw new Error('클립 시작·종료 시간은 1:52 또는 초 단위로 입력하며 시작 < 종료여야 합니다.');
    }
    return { start, end };
  }

  async function _flushTimeDraftsUnlocked(excludeKey = '') {
    if (!state || state.busy || timeDrafts.size === 0) return;
    const targetId = state.id;
    const hookDrafts = new Map();
    const recipeDrafts = new Map();
    const flushedEntries = [];
    for (const [key, draft] of timeDrafts.entries()) {
      if (key === excludeKey) continue;
      const [group, id] = key.split(':');
      const range = parseDraftRange(draft);
      if (group === 'hook') hookDrafts.set(id, range);
      else if (group === 'recipe') recipeDrafts.set(id, range);
      flushedEntries.push([key, draft]);
    }
    if (!flushedEntries.length) return;
    const payload = {};
    if (hookDrafts.size) {
      payload.hooks = state.hooks.map(item =>
        hookDrafts.has(item.id) ? { ...item, ...hookDrafts.get(item.id) } : item,
      );
    }
    if (recipeDrafts.size) {
      payload.recipes = state.recipes.map(item =>
        recipeDrafts.has(item.id) ? { ...item, ...recipeDrafts.get(item.id) } : item,
      );
    }
    const next = await api(`/jobs/${targetId}/candidates`, 'POST', payload);
    if (!state || state.id !== targetId) return;
    for (const [key, draft] of flushedEntries) {
      if (timeDrafts.get(key) === draft) timeDrafts.delete(key);
    }
    hooksSignature = '';
    recipesSignature = '';
    apply(next);
  }

  function updateCandidateItem(group, id, updater, { deleting = false } = {}) {
    return enqueueMutation(async () => {
      if (!state || state.busy || busyTransitioning) return;
      const targetId = state.id;
      const key = draftKey(group, id);
      if (deleting) {
        timeDrafts.delete(key);
      }
      await _flushTimeDraftsUnlocked(deleting ? key : '');
      if (!state || state.id !== targetId || state.busy || busyTransitioning) return;
      const list = group === 'hook' ? state.hooks : state.recipes;
      const updated = list.map(item => (item.id === id ? updater(item) : item));
      const payload = group === 'hook' ? { hooks: updated } : { recipes: updated };
      const next = await api(`/jobs/${targetId}/candidates`, 'POST', payload);
      if (!state || state.id !== targetId) return;
      apply(next);
    });
  }

  function toggleAllCandidates(group) {
    return enqueueMutation(async () => {
      if (!state || state.busy || busyTransitioning) return;
      const targetId = state.id;
      await _flushTimeDraftsUnlocked();
      if (!state || state.id !== targetId || state.busy || busyTransitioning) return;
      const list = group === 'hook' ? (state.hooks || []) : (state.recipes || []);
      if (!list.length) return;
      const allSelected = list.every(item => Boolean(item.selected));
      const nextSelected = !allSelected;
      const updated = list.map(item => ({ ...item, selected: nextSelected }));
      const payload = group === 'hook' ? { hooks: updated } : { recipes: updated };
      const next = await api(`/jobs/${targetId}/candidates`, 'POST', payload);
      if (!state || state.id !== targetId) return;
      apply(next);
    });
  }

  function saveCandidateTiming(group, id) {
    return enqueueMutation(async () => {
      if (!state || state.busy || busyTransitioning) return;
      const targetId = state.id;
      const key = draftKey(group, id);
      const draft = timeDrafts.get(key);
      if (!draft) return;

      const { start, end } = parseDraftRange(draft);
      const list = group === 'hook' ? state.hooks : state.recipes;
      const updated = list.map(item =>
        item.id === id ? { ...item, start, end } : item,
      );
      const next = await api(
        `/jobs/${targetId}/candidates`,
        'POST',
        group === 'hook' ? { hooks: updated } : { recipes: updated },
      );
      if (!state || state.id !== targetId) return;
      if (timeDrafts.get(key) === draft) timeDrafts.delete(key);
      hooksSignature = '';
      recipesSignature = '';
      apply(next);
    });
  }

  function renderCandidateList(targetId, group, items, busy) {
    const target = $(targetId);
    target.replaceChildren();
    if (!items || !items.length) {
      const emptyMsg = !state
        ? (group === 'hook' ? '분석이 완료되면 후킹 후보가 표시됩니다.' : '분석이 완료되면 핵심 레시피 구간이 표시됩니다.')
        : state.busy
          ? '분석 결과를 정리하는 중입니다…'
          : (group === 'hook' ? '추출된 후킹 후보가 없습니다. 왼쪽에서 직접 추가할 수 있습니다.' : '추출된 레시피 구간이 없습니다. 왼쪽에서 직접 추가할 수 있습니다.');
      target.append(el('div', emptyMsg, 'rc-empty'));
      return;
    }

    for (const item of items) {
      const card = el('div', undefined, 'rc-item');
      card.dataset.id = item.id;

      const head = el('div', undefined, 'rc-item-head');
      const checkbox = el('input');
      checkbox.type = 'checkbox';
      checkbox.checked = Boolean(item.selected);
      checkbox.disabled = busy;
      checkbox.setAttribute('aria-label', `${item.text || item.id} 선택`);
      checkbox.onchange = action(() => {
        const checked = checkbox.checked;
        return updateCandidateItem(group, item.id, c => ({ ...c, selected: checked }));
      });

      const main = el('div', undefined, 'rc-item-main');
      const badges = el('div', undefined, 'rc-item-badges');

      if (group === 'hook') {
        badges.append(el('span', HOOK_KINDS[item.kind] || item.kind, 'rc-tag kind'));
        if (item.score !== undefined && item.score !== null) {
          badges.append(el('span', `${item.score}점`, 'rc-tag score'));
        }
        if (item.energy === 'peak') {
          badges.append(el('span', '에너지 피크', 'rc-tag energy-peak'));
        } else if (item.energy === 'high') {
          badges.append(el('span', '높은 에너지', 'rc-tag energy-high'));
        }
      } else {
        badges.append(el('span', RECIPE_KINDS[item.kind] || item.kind, 'rc-tag kind'));
        if (item.priority === 'essential') {
          badges.append(el('span', '필수', 'rc-tag priority-essential'));
        } else if (item.priority === 'helpful') {
          badges.append(el('span', '보조', 'rc-tag'));
        }
        if (item.recovered_from_reference) {
          badges.append(el('span', '참고 복구', 'rc-tag recovered'));
        }
      }

      if (item.manual) {
        badges.append(el('span', '수동', 'rc-tag manual'));
      }

      const dur = Math.max(0, (Number(item.end) || 0) - (Number(item.start) || 0));
      badges.append(
        el(
          'span',
          `${formatTime(item.start)} – ${formatTime(item.end)} (${dur.toFixed(1)}초)`,
          'rc-item-time',
        ),
      );

      main.append(badges);
      main.append(el('p', item.text || '', 'rc-item-text'));
      if (group === 'hook' && item.reason) {
        main.append(el('p', item.reason, 'rc-item-reason'));
      }

      head.append(checkbox, main);
      card.append(head);

      const controls = el('div', undefined, 'rc-item-controls');
      const key = draftKey(group, item.id);
      const savedDraft = timeDrafts.get(key);
      const startInput = el('input');
      startInput.type = 'text';
      startInput.inputMode = 'decimal';
      startInput.placeholder = '0:00';
      startInput.className = 'rc-time-input';
      startInput.value = savedDraft ? savedDraft.start : formatTimeInput(item.start);
      startInput.disabled = busy;
      startInput.setAttribute('aria-label', `${item.text || item.id} 시작 시간`);

      const endInput = el('input');
      endInput.type = 'text';
      endInput.inputMode = 'decimal';
      endInput.placeholder = '0:00';
      endInput.className = 'rc-time-input';
      endInput.value = savedDraft ? savedDraft.end : formatTimeInput(item.end);
      endInput.disabled = busy;
      endInput.setAttribute('aria-label', `${item.text || item.id} 종료 시간`);

      const syncDraft = () => {
        timeDrafts.set(key, { start: startInput.value, end: endInput.value });
      };
      startInput.oninput = syncDraft;
      endInput.oninput = syncDraft;
      startInput.onchange = action(() => {
        syncDraft();
        return saveCandidateTiming(group, item.id);
      });
      endInput.onchange = action(() => {
        syncDraft();
        return saveCandidateTiming(group, item.id);
      });

      const startLabel = el('label', '시작');
      startLabel.append(startInput);
      const endLabel = el('label', '종료');
      endLabel.append(endInput);

      const playBtn = el('button', '구간 재생', 'secondary');
      playBtn.type = 'button';
      playBtn.dataset.rcPlayId = item.id;
      playBtn.dataset.rcPlayGroup = group;
      playBtn.disabled = !state?.video_ready;
      playBtn.onclick = action(async () => {
        const targetId = state?.id;
        if (!targetId) return;
        if (timeDrafts.has(key)) {
          await saveCandidateTiming(group, item.id);
        }
        if (!state || state.id !== targetId) return;
        const latestList = group === 'hook' ? state.hooks : state.recipes;
        const latest = latestList.find(c => c.id === item.id) || item;
        playSegment(group, latest);
      });

      controls.append(startLabel, endLabel, playBtn);

      if (item.manual) {
        const delBtn = el('button', '삭제', 'ghost');
        delBtn.type = 'button';
        delBtn.disabled = busy;
        delBtn.onclick = action(() =>
          updateCandidateItem(group, item.id, c => ({ ...c, deleted: true }), { deleting: true }),
        );
        controls.append(delBtn);
      }

      card.append(controls);
      target.append(card);
    }

    syncPlayButtons();
  }

  function renderMissingItems(missingItems) {
    const box = $('rcMissingBox');
    box.replaceChildren();
    if (!missingItems || !missingItems.length) {
      box.hidden = true;
      return;
    }
    box.hidden = false;
    box.append(el('strong', `참고 레시피 대비 누락 의심 항목 (${missingItems.length}건)`));
    const list = el('ul');
    for (const entry of missingItems) {
      const li = el('li');
      li.append(el('span', entry.item || ''));
      if (entry.reason) {
        li.append(document.createTextNode(` — ${entry.reason}`));
      }
      list.append(li);
    }
    box.append(list);
  }

  function setDirMsg(text, kind = '') {
    const node = $('rcDownloadDirMsg');
    if (!node) return;
    node.textContent = text;
    node.className = 'rc-dir-msg' + (kind ? ` is-${kind}` : '');
  }

  async function loadDownloadSettings() {
    const res = await api('/settings');
    savedDownloadDir = res.download_dir || '';
    const input = $('rcDownloadDir');
    if (input) input.value = savedDownloadDir;
  }

  function bindDownloadLink(linkEl, jobId, kind, filename = '') {
    linkEl.addEventListener('click', async event => {
      const dir = ($('rcDownloadDir')?.value || '').trim();
      if (!dir) return;
      event.preventDefault();
      clearError();
      setDirMsg('선택한 경로에 파일을 저장하는 중…');
      try {
        const res = await api(`/jobs/${jobId}/save`, 'POST', {
          kind,
          filename: filename || undefined,
          directory: dir,
        });
        lastSavedPath = res.saved_path || '';
        setDirMsg(`저장 완료: ${res.saved_path}`, 'ok');
      } catch (err) {
        setDirMsg(err?.message || String(err), 'err');
      }
    });
  }

  function renderResults(job) {
    const target = $('rcResults');
    target.replaceChildren();

    if (!job) {
      $('rcResultSummary').textContent = '';
      target.append(el('p', '선택한 클립을 추출하면 개별 MP4, 전체 ZIP, 캡컷 프로젝트가 이곳에 준비됩니다.', 'rc-empty'));
      return;
    }

    if (job.busy && job.status === 'exporting') {
      $('rcResultSummary').textContent = '생성 중…';
      const prog = el('div', undefined, 'rc-export-progress');
      const spin = el('span', undefined, 'rc-spinner');
      spin.setAttribute('aria-hidden', 'true');
      prog.append(spin, el('span', job.message || '클립 및 캡컷 프로젝트를 생성하고 있습니다…'));
      target.append(prog);
      return;
    }

    const exp = job.export;
    if (!exp) {
      $('rcResultSummary').textContent = '';
      target.append(el('p', '선택한 클립을 추출하면 개별 MP4, 전체 ZIP, 캡컷 프로젝트가 이곳에 준비됩니다.', 'rc-empty'));
      return;
    }

    const durSec = (Number(exp.duration_us) || 0) / 1e6;
    $('rcResultSummary').textContent = `클립 ${exp.clip_count || 0}개 · ${formatTime(durSec)}`;

    const head = el('div', undefined, 'rc-result-head');
    head.append(el('strong', `캡컷 프로젝트: ${exp.project_name || job.project_title || '레시피 압축'}`));
    const metaLabel = exp.include_source && exp.source_ready
      ? `알쿡_템플릿_v5 · 총 ${formatTime(durSec)} · 클립 ${exp.clip_count || 0}개 · 원본 영상 포함`
      : `알쿡_템플릿_v5 · 총 ${formatTime(durSec)} · 클립 ${exp.clip_count || 0}개`;
    head.append(el('span', metaLabel, 'rc-meta'));
    target.append(head);

    const actions = el('div', undefined, 'rc-result-actions');
    const openBtn = el('button', '캡컷에서 열기', '');
    openBtn.type = 'button';
    openBtn.id = 'rcOpenCapcut';
    openBtn.disabled = job.busy || !job.capcut_ready;
    openBtn.onclick = action(async () => {
      const targetId = job.id;
      openBtn.disabled = true;
      capcutIsError = false;
      capcutMessage = '캡컷에 프로젝트를 등록하는 중…';
      const statusNode = $('rcCapcutStatus');
      if (statusNode) {
        statusNode.classList.remove('is-err');
        statusNode.textContent = capcutMessage;
      }
      try {
        const res = await api(`/jobs/${targetId}/open-capcut`, 'POST', {});
        if (!state || state.id !== targetId) return;
        const msg = res.message || '';
        const pname = res.project_name || '';
        capcutMessage = msg && pname && !msg.includes(pname)
          ? `${msg} (${pname})`
          : (msg || (pname ? `캡컷 프로젝트 준비 완료: ${pname}` : '캡컷을 열었습니다.'));
        capcutIsError = false;
      } catch (err) {
        if (!state || state.id !== targetId) return;
        capcutMessage = err.message;
        capcutIsError = true;
      } finally {
        if (!state || state.id !== targetId) return;
        openBtn.disabled = !state || state.busy || !state.capcut_ready;
        const latestNode = $('rcCapcutStatus');
        if (latestNode) {
          latestNode.textContent = capcutMessage;
          latestNode.classList.toggle('is-err', capcutIsError);
        }
      }
    });
    actions.append(openBtn);

    if (exp.zip_ready) {
      const zipLink = el('a', 'clips.zip 다운로드 ↓', 'rc-dl-btn');
      zipLink.href = `/api/recipe-compressor/jobs/${job.id}/zip`;
      bindDownloadLink(zipLink, job.id, 'zip');
      actions.append(zipLink);
    }

    if (exp.include_source && exp.source_ready) {
      const sourceLink = el('a', '원본 영상 다운로드 ↓', 'rc-dl-btn');
      sourceLink.href = `/api/recipe-compressor/jobs/${job.id}/source`;
      bindDownloadLink(sourceLink, job.id, 'source');
      actions.append(sourceLink);
    }

    if (exp.draft_ready) {
      const draftLink = el('a', 'draft_content.json ↓', 'rc-dl-btn');
      draftLink.href = `/api/recipe-compressor/jobs/${job.id}/draft`;
      bindDownloadLink(draftLink, job.id, 'draft');
      actions.append(draftLink);
    }
    target.append(actions);

    const statusLine = el('p', capcutMessage, capcutIsError ? 'rc-capcut-status is-err' : 'rc-capcut-status');
    statusLine.id = 'rcCapcutStatus';
    statusLine.setAttribute('role', 'status');
    target.append(statusLine);

    if (Array.isArray(exp.clips) && exp.clips.length) {
      const ul = el('ul', undefined, 'rc-clip-links');
      for (const clip of exp.clips) {
        const li = el('li');
        const top = el('div', undefined, 'rc-clip-row-top');
        const grpLabel = clip.group === 'hook' ? '후킹' : '레시피';
        top.append(el('span', grpLabel, 'rc-tag'));
        const a = el('a', `${clip.filename} · MP4 ↓`);
        a.href = `/api/recipe-compressor/jobs/${job.id}/clips/${encodeURIComponent(clip.filename)}`;
        bindDownloadLink(a, job.id, 'clip', clip.filename);
        top.append(a);
        li.append(top);
        const infoParts = [];
        if (clip.text) infoParts.push(clip.text);
        infoParts.push(`${formatTime(clip.start)} – ${formatTime(clip.end)} (${Number(clip.duration || 0).toFixed(1)}초)`);
        li.append(el('span', infoParts.join(' · '), 'rc-clip-snippet'));
        ul.append(li);
      }
      target.append(ul);
    }
  }

  function apply(next, { syncInputs = false } = {}) {
    const prevStatus = state?.status;
    const switched = !state || state.id !== next.id;
    if (switched) {
      timeDrafts.clear();
      hooksSignature = '';
      recipesSignature = '';
      resultsSignature = '';
      refDirty = false;
      titleDirty = false;
      capcutMessage = '';
      capcutIsError = false;
      lastServerError = '';
      activeSegment = null;
      if (mediaUrl) resetPlayer();
    } else if (next.status === 'exporting' && prevStatus !== 'exporting') {
      capcutMessage = '';
      capcutIsError = false;
    }

    state = next;
    localStorage.setItem(STORAGE_KEY, state.id);
    const url = new URL(location.href);
    url.searchParams.set('job', state.id);
    window.history.replaceState(null, '', url);

    if (syncInputs || switched || (!titleDirty && document.activeElement !== $('rcProjectTitle'))) {
      $('rcProjectTitle').value = state.project_title || '';
    }
    if (syncInputs || switched) {
      $('rcUrl').value = state.url || '';
      $('rcIncludeSource').checked = Boolean(state.export?.include_source);
    }

    const busy = Boolean(state.busy);
    const badge = $('rcBadge');
    badge.textContent = STATUS_LABELS[state.status] || state.status;
    badge.classList.toggle('is-loading', busy);
    badge.classList.toggle('is-ready', !busy && ['ready', 'exported'].includes(state.status));
    badge.classList.toggle('is-error', !busy && state.status === 'error');

    const metaParts = [];
    if (state.video_title) metaParts.push(state.video_title);
    if (state.duration > 0) metaParts.push(`길이 ${formatTime(state.duration)}`);
    if (state.subtitle_source) metaParts.push(SUBTITLE_SOURCES[state.subtitle_source] || state.subtitle_source);
    if (state.segment_count > 0) metaParts.push(`자막 ${state.segment_count}구간`);
    $('rcMeta').textContent = metaParts.join(' · ');

    $('rcStatus').textContent = state.message || '';
    $('rcCancel').hidden = !busy;
    $('rcCancel').disabled = !busy;

    const u = state.usage || {};
    if (u.calls !== undefined && (u.calls > 0 || u.cache_hits > 0)) {
      const tokenPart = u.tokens_available && u.calls
        ? ` · 입력 ${u.input_tokens} / 출력 ${u.output_tokens} 토큰`
        : u.calls
          ? ` · 입력 ${u.input_chars}자`
          : '';
      $('rcUsage').textContent = `AI 호출 ${u.calls}회 · 캐시 재사용 ${u.cache_hits || 0}건${tokenPart}`;
    } else {
      $('rcUsage').textContent = '';
    }

    if (state.error) {
      lastServerError = state.error;
      showError(state.error);
    } else if (lastServerError) {
      lastServerError = '';
      clearError();
    }

    // Reference recipe box
    if (refJobId !== state.id || (!refDirty && document.activeElement !== $('rcRefText'))) {
      refJobId = state.id;
      $('rcRefText').value = state.reference_text || '';
    }
    const refWarn = $('rcRefWarning');
    if (state.reference_warning) {
      refWarn.textContent = state.reference_warning;
      refWarn.hidden = false;
    } else {
      refWarn.hidden = true;
      refWarn.textContent = '';
    }
    $('rcRefSummaryState').textContent = state.reference_text
      ? `${state.reference_text.length.toLocaleString('ko-KR')}자 수집됨`
      : state.reference_warning
        ? '자동 수집 안내 확인'
        : '수집된 참고 텍스트 없음';
    $('rcRefRecheck').disabled = busy || !state.segment_count;

    // Form & manual clip controls
    $('rcStart').disabled = busy;
    $('rcHistory').disabled = busy;
    $('rcNewJob').disabled = busy;
    $('rcIncludeSource').disabled = busy;
    const canManual = Boolean(state && !busy && state.duration > 0);
    $('rcAddHook').disabled = !canManual;
    $('rcAddRecipe').disabled = !canManual;

    syncPlayer(state);
    renderMissingItems(state.missing_items || []);

    const nextHooksSig = JSON.stringify([state.hooks, busy, state.video_ready]);
    if (nextHooksSig !== hooksSignature) {
      hooksSignature = nextHooksSig;
      renderCandidateList('rcHooksList', 'hook', state.hooks || [], busy);
    }

    const nextRecipesSig = JSON.stringify([state.recipes, busy, state.video_ready]);
    if (nextRecipesSig !== recipesSignature) {
      recipesSignature = nextRecipesSig;
      renderCandidateList('rcRecipesList', 'recipe', state.recipes || [], busy);
    }

    const nextResultsSig = JSON.stringify([state.export, state.busy, state.status, state.capcut_ready, state.message]);
    if (nextResultsSig !== resultsSignature) {
      resultsSignature = nextResultsSig;
      renderResults(state);
    }

    updateTotals();

    if (Array.from($('rcHistory').options).some(opt => opt.value === state.id)) {
      $('rcHistory').value = state.id;
    }

    if (shouldKeepPolling(state)) {
      schedulePoll(state.id);
    } else {
      stopPolling();
      loadHistory().catch(() => {});
    }
  }

  function resetToNewJob() {
    stopPolling();
    localStorage.removeItem(STORAGE_KEY);
    const url = new URL(location.href);
    url.searchParams.delete('job');
    window.history.replaceState(null, '', url);

    state = null;
    refJobId = '';
    refDirty = false;
    titleDirty = false;
    capcutMessage = '';
    capcutIsError = false;
    lastServerError = '';
    timeDrafts.clear();
    hooksSignature = '';
    recipesSignature = '';
    resultsSignature = '';

    clearError();
    resetPlayer();
    $('rcProjectTitle').value = '';
    $('rcUrl').value = '';
    $('rcHistory').value = '';
    $('rcBadge').textContent = '대기 중';
    $('rcBadge').className = 'rc-badge';
    $('rcMeta').textContent = '';
    $('rcStatus').textContent = '프로젝트 타이틀과 유튜브 URL을 입력한 뒤 분석 시작을 눌러주세요.';
    $('rcUsage').textContent = '';
    $('rcCancel').hidden = true;
    $('rcRefText').value = '';
    $('rcRefWarning').hidden = true;
    $('rcRefSummaryState').textContent = '분석 시 자동 수집';
    $('rcRefRecheck').disabled = true;
    $('rcAddHook').disabled = true;
    $('rcAddRecipe').disabled = true;
    $('rcIncludeSource').checked = false;
    $('rcIncludeSource').disabled = false;
    $('rcMissingBox').hidden = true;
    setSectionCollapsed('rcHooksSection', 'rcHooksBody', 'rcHooksCollapse', false);
    setSectionCollapsed('rcRecipesSection', 'rcRecipesBody', 'rcRecipesCollapse', false);
    renderCandidateList('rcHooksList', 'hook', [], false);
    renderCandidateList('rcRecipesList', 'recipe', [], false);
    renderResults(null);
    updateTotals();
  }

  async function loadHistory() {
    const data = await api('/jobs');
    const select = $('rcHistory');
    const currentId = state?.id || '';
    select.replaceChildren(new Option('이전 작업 선택', ''));
    for (const job of data.jobs || []) {
      const label = job.project_title || job.video_title || job.url || job.id;
      const statusTxt = STATUS_LABELS[job.status] || job.status;
      select.append(new Option(`${label} (${statusTxt})`, job.id));
    }
    if (currentId && Array.from(select.options).some(opt => opt.value === currentId)) {
      select.value = currentId;
    }
  }

  function addManual(group) {
    return enqueueMutation(async () => {
      if (!state || state.busy || busyTransitioning) return;
      const targetId = state.id;
      await _flushTimeDraftsUnlocked();
      if (!state || state.id !== targetId || state.busy || busyTransitioning) return;
      const rawStart = $('rcManualStart').value.trim();
      const rawEnd = $('rcManualEnd').value.trim();
      if (!rawStart || !rawEnd) {
        throw new Error('직접 추가할 시작·종료 시간을 모두 입력해주세요.');
      }
      const startVal = parseTimeInput(rawStart);
      const endVal = parseTimeInput(rawEnd);
      if (!Number.isFinite(startVal) || !Number.isFinite(endVal) || startVal < 0 || endVal <= startVal) {
        throw new Error('직접 추가할 시작·종료 시간을 1:52 또는 초 단위로 올바르게 입력해주세요 (시작 < 종료).');
      }
      const text = $('rcManualText').value.trim();
      const next = await api(`/jobs/${targetId}/manual-clip`, 'POST', {
        group,
        start: startVal,
        end: endVal,
        text,
      });
      if (!state || state.id !== targetId) return;
      $('rcManualText').value = '';
      apply(next);
    });
  }

  // Event wiring
  $('rcForm').addEventListener('submit', action(async () => {
    const url = $('rcUrl').value.trim();
    const projectTitle = $('rcProjectTitle').value.trim();
    if (!url) throw new Error('YouTube 단일 영상 URL을 입력해주세요.');
    $('rcStart').disabled = true;
    try {
      const created = await api('/jobs', 'POST', { url, project_title: projectTitle });
      titleDirty = false;
      refDirty = false;
      apply(created, { syncInputs: true });
      await loadHistory();
    } catch (err) {
      $('rcStart').disabled = Boolean(state?.busy);
      throw err;
    }
  }));

  $('rcProjectTitle').addEventListener('input', () => {
    titleDirty = true;
  });

  $('rcProjectTitle').addEventListener('change', action(() => enqueueMutation(async () => {
    if (!state || state.busy || busyTransitioning) return;
    const targetId = state.id;
    const next = await api(`/jobs/${targetId}/candidates`, 'POST', {
      project_title: $('rcProjectTitle').value.trim(),
    });
    if (!state || state.id !== targetId) return;
    titleDirty = false;
    apply(next);
  })));

  $('rcCancel').addEventListener('click', action(async () => {
    if (!state) return;
    const targetId = state.id;
    $('rcCancel').disabled = true;
    await api(`/jobs/${targetId}/cancel`, 'POST', {});
    if (!state || state.id !== targetId) return;
    const refreshed = await api(`/jobs/${targetId}`);
    if (!state || state.id !== targetId) return;
    apply(refreshed);
  }));

  $('rcRefText').addEventListener('input', () => {
    refDirty = true;
  });

  $('rcRefRecheck').addEventListener('click', action(() => enqueueMutation(async () => {
    if (!state || state.busy || busyTransitioning) return;
    const targetId = state.id;
    busyTransitioning = true;
    try {
      await _flushTimeDraftsUnlocked();
      if (!state || state.id !== targetId || state.busy) return;
      const next = await api(`/jobs/${targetId}/reference`, 'POST', {
        reference_text: $('rcRefText').value,
      });
      if (!state || state.id !== targetId) return;
      refDirty = false;
      apply(next);
    } finally {
      busyTransitioning = false;
    }
  })));

  $('rcMarkStart').addEventListener('click', () => {
    $('rcManualStart').value = formatTimeInput($('rcPlayer').currentTime || 0);
  });

  $('rcMarkEnd').addEventListener('click', () => {
    $('rcManualEnd').value = formatTimeInput($('rcPlayer').currentTime || 0);
  });

  $('rcAddHook').addEventListener('click', action(() => addManual('hook')));
  $('rcAddRecipe').addEventListener('click', action(() => addManual('recipe')));

  $('rcHookToggleAll').addEventListener('click', action(() => toggleAllCandidates('hook')));
  $('rcRecipeToggleAll').addEventListener('click', action(() => toggleAllCandidates('recipe')));

  $('rcHooksCollapse').addEventListener('click', () => {
    const collapsed = !$('rcHooksBody').hidden;
    setSectionCollapsed('rcHooksSection', 'rcHooksBody', 'rcHooksCollapse', collapsed);
  });

  $('rcRecipesCollapse').addEventListener('click', () => {
    const collapsed = !$('rcRecipesBody').hidden;
    setSectionCollapsed('rcRecipesSection', 'rcRecipesBody', 'rcRecipesCollapse', collapsed);
  });

  $('rcSubmit').addEventListener('click', action(() => enqueueMutation(async () => {
    if (!state || state.busy || busyTransitioning) return;
    const targetId = state.id;
    busyTransitioning = true;
    try {
      await _flushTimeDraftsUnlocked();
      if (!state || state.id !== targetId || state.busy) return;
      capcutMessage = '';
      capcutIsError = false;
      const projectTitle = $('rcProjectTitle').value.trim();
      const next = await api(`/jobs/${targetId}/export`, 'POST', {
        project_title: projectTitle || undefined,
        include_source: Boolean($('rcIncludeSource').checked),
      });
      if (!state || state.id !== targetId) return;
      titleDirty = false;
      apply(next);
    } finally {
      busyTransitioning = false;
    }
  })));

  $('rcHistory').addEventListener('change', action(async () => {
    const id = $('rcHistory').value;
    if (!id) return;
    const job = await api(`/jobs/${id}`);
    apply(job, { syncInputs: true });
  }));

  $('rcNewJob').addEventListener('click', () => {
    resetToNewJob();
  });

  $('rcDownloadDir').addEventListener('input', () => {
    const val = $('rcDownloadDir').value.trim();
    setDirMsg(val !== savedDownloadDir ? '변경됨 · 저장을 눌러 적용하세요' : '');
  });

  $('rcDownloadDir').addEventListener('keydown', event => {
    if (event.key === 'Enter') {
      event.preventDefault();
      $('rcSaveDir').click();
    }
  });

  $('rcSaveDir').addEventListener('click', async () => {
    const btn = $('rcSaveDir');
    btn.disabled = true;
    try {
      const res = await api('/settings', 'POST', { download_dir: $('rcDownloadDir').value });
      savedDownloadDir = res.download_dir || '';
      $('rcDownloadDir').value = savedDownloadDir;
      lastSavedPath = '';
      setDirMsg(
        savedDownloadDir
          ? `저장 위치가 변경되었습니다: ${savedDownloadDir}`
          : '브라우저 기본 다운로드 폴더를 사용하도록 설정했습니다.',
        'ok',
      );
    } catch (err) {
      setDirMsg(err?.message || String(err), 'err');
    } finally {
      btn.disabled = false;
    }
  });

  $('rcChooseDir').addEventListener('click', async () => {
    const btn = $('rcChooseDir');
    btn.disabled = true;
    setDirMsg('폴더 선택 창이 열렸습니다. (다른 창 뒤에 있을 수 있어요)');
    try {
      const res = await api('/choose-folder', 'POST', {});
      if (res.cancelled) {
        setDirMsg('');
        return;
      }
      savedDownloadDir = res.download_dir || '';
      $('rcDownloadDir').value = savedDownloadDir;
      lastSavedPath = '';
      setDirMsg(`저장 위치가 변경되었습니다: ${savedDownloadDir}`, 'ok');
    } catch (err) {
      setDirMsg(err?.message || String(err), 'err');
    } finally {
      btn.disabled = false;
    }
  });

  $('rcOpenDir').addEventListener('click', async () => {
    const btn = $('rcOpenDir');
    btn.disabled = true;
    try {
      const res = await api('/open-folder', 'POST', { path: lastSavedPath || undefined });
      if (res.opened) setDirMsg(`폴더를 열었습니다: ${res.opened}`, 'ok');
    } catch (err) {
      setDirMsg(err?.message || String(err), 'err');
    } finally {
      btn.disabled = false;
    }
  });

  // Video player loop & state listeners
  const player = $('rcPlayer');
  for (const evt of ['play', 'pause', 'ended', 'emptied']) {
    player.addEventListener(evt, syncPlayButtons);
  }
  player.addEventListener('timeupdate', () => {
    if (!activeSegment) return;
    if (player.currentTime >= activeSegment.end) {
      if ($('rcLoop').checked) {
        player.currentTime = Math.max(0, activeSegment.start);
      } else {
        player.pause();
        activeSegment = null;
        syncPlayButtons();
      }
    }
  });
  player.addEventListener('error', () => {
    if (mediaUrl) {
      showError(new Error('원본 영상을 브라우저에서 재생하지 못했습니다.'));
    }
  });

  // Initial load: restore job from ?job= or localStorage
  (async () => {
    await Promise.all([loadHistory(), loadDownloadSettings()]);
    const initialId = new URLSearchParams(location.search).get('job') || localStorage.getItem(STORAGE_KEY);
    if (initialId) {
      try {
        const job = await api(`/jobs/${initialId}`);
        apply(job, { syncInputs: true });
      } catch {
        localStorage.removeItem(STORAGE_KEY);
      }
    } else {
      updateTotals();
    }
  })().catch(showError);
})();
