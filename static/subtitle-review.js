// CapCut 자막 검수 — /helper#subtitles
(() => {
  const el = (id) => document.getElementById(id);
  const esc = (s) => String(s ?? '').replace(/[&<>"]/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[c]));
  const LABELS = { typo: '오타', ingredient: '재료명', spelling: '맞춤법', number: '숫자', spacing: '띄어쓰기', sync: '싱크',
    filler: '추임새', split: '분할', delete: '삭제', add: '추가', move: '트랙 이동', style: '스타일', check: '확인 필요' };
  const SETTINGS = { projects_dir: 'sr-projects-dir', asr_model: 'sr-asr-model', watermark_name: 'sr-watermark',
    font_title: 'sr-font-title', body_size: 'sr-body-size', body_stroke: 'sr-body-stroke', fillers: 'sr-fillers',
    hook_size: 'sr-hook-size', hook_y: 'sr-hook-y', max_line_ratio: 'sr-line-ratio', min_duration: 'sr-min-duration' };
  const CHECKS = { body_style: 'sr-body-style', full_width: 'sr-full-width', hook_stroke: 'sr-hook-stroke', attach_units: 'sr-attach-units' };
  const JOB_KEY = 'subtitleReview.job';
  let started = false, job = null, timer = null, filter = '', defaults = {};
  const choices = new Map();   // item id → {accepted, text}

  async function call(method, url, body) {
    const opt = { method, headers: {} };
    if (body !== undefined) { opt.headers['Content-Type'] = 'application/json'; opt.body = JSON.stringify(body); }
    const r = await fetch(url, opt);
    const data = await r.json().catch(() => ({}));
    if (!r.ok) { const e = new Error(data.error || ('요청 실패 (' + r.status + ')')); e.code = data.code; throw e; }
    return data;
  }
  const notify = (msg, err) => (typeof toast === 'function' ? toast(msg, err) : alert(msg));
  const sec = (v) => (v == null ? '' : Number(v).toFixed(2));

  // ---- 설정 ---------------------------------------------------------------------------------
  function fillSettings(cfg) {
    for (const [k, id] of Object.entries(SETTINGS)) el(id).value = cfg[k] ?? '';
    for (const [k, id] of Object.entries(CHECKS)) el(id).checked = !!cfg[k];
  }
  function readSettings() {
    const out = {};
    for (const [k, id] of Object.entries(SETTINGS)) out[k] = el(id).type === 'number' ? Number(el(id).value) : el(id).value.trim();
    for (const [k, id] of Object.entries(CHECKS)) out[k] = el(id).checked;
    return out;
  }
  async function loadSettings() {
    const data = await call('GET', '/api/helper/settings');
    defaults = data.subtitle_review_defaults || {};
    fillSettings(data.subtitle_review || defaults);
  }
  async function saveSettings() {
    try {
      const data = await call('PUT', '/api/helper/settings', { subtitle_review: readSettings() });
      fillSettings(data.subtitle_review);
      el('sr-settings-state').textContent = '저장됨';
      notify('자막 검수 설정을 저장했습니다');
      loadProjects();
    } catch (e) { notify(e.message, true); }
  }

  // ---- 프로젝트·이력 ---------------------------------------------------------------------------
  async function loadProjects() {
    const sel = el('sr-project');
    try {
      const data = await call('GET', '/api/subtitle-review/projects');
      el('sr-root').textContent = '폴더: ' + data.root;
      sel.innerHTML = data.projects.length
        ? data.projects.map((p) => `<option value="${esc(p.id)}">${esc(p.name)} · ${new Date(p.modified * 1000).toLocaleString('ko-KR')}</option>`).join('')
        : '<option value="">프로젝트가 없습니다 · 검수 설정에서 폴더를 확인해주세요</option>';
    } catch (e) { sel.innerHTML = `<option value="">${esc(e.message)}</option>`; }
  }
  async function loadHistory() {
    try {
      const data = await call('GET', '/api/subtitle-review/jobs');
      el('sr-history').innerHTML = '<option value="">이전 검수 열기…</option>' + data.jobs.map((j) =>
        `<option value="${esc(j.id)}">${esc(j.project?.name)} · ${new Date(j.created * 1000).toLocaleString('ko-KR')} · ${esc(j.status)}</option>`).join('');
    } catch { /* 이력은 선택 사항 */ }
  }

  // ---- 작업 진행 ---------------------------------------------------------------------------------
  async function start() {
    const project = el('sr-project').value;
    if (!project) return notify('프로젝트를 선택해주세요', true);
    el('sr-start').disabled = true;
    try {
      const state = await call('POST', '/api/subtitle-review/jobs', { project_id: project, ingredients: el('sr-ingredients').value });
      open(state.id);
    } catch (e) { notify(e.message, true); }
    finally { el('sr-start').disabled = false; }
  }
  async function open(id) {
    clearTimeout(timer);
    try { localStorage.setItem(JOB_KEY, id); } catch {}
    choices.clear();
    await poll(id);
  }
  async function poll(id) {
    let state;
    try { state = await call('GET', '/api/subtitle-review/jobs/' + id); }
    catch (e) { try { localStorage.removeItem(JOB_KEY); } catch {} return; }
    job = state;
    render();
    if (state.busy) timer = setTimeout(() => poll(id), 1000);
    else loadHistory();
  }
  async function cancel() {
    if (!job) return;
    try { await call('POST', `/api/subtitle-review/jobs/${job.id}/cancel`); } catch (e) { notify(e.message, true); }
  }

  // ---- 화면 ----------------------------------------------------------------------------------------
  function render() {
    const busy = job.busy;
    el('sr-progress').classList.toggle('hidden', !busy && !['failed', 'cancelled', 'interrupted'].includes(job.status));
    el('sr-progress-title').textContent = busy ? `${job.project?.name || ''} 분석 중` : (job.status === 'failed' ? '검수 실패' : '검수 중단');
    el('sr-bar').style.width = (job.progress || 0) + '%';
    el('sr-message').textContent = job.message || '';
    el('sr-cancel').classList.toggle('hidden', !busy);
    const warnings = job.warnings || [];
    el('sr-warnings').classList.toggle('hidden', !warnings.length);
    el('sr-warnings').innerHTML = warnings.map((w) => `<p class="sr-warning">⚠️ ${esc(w)}</p>`).join('');
    const ready = ['ready', 'applied'].includes(job.status);
    el('sr-review').classList.toggle('hidden', !ready);
    renderResult();
    if (!ready) return;
    for (const item of job.items) if (!choices.has(item.id)) choices.set(item.id, { accepted: item.accepted, text: item.text });
    el('sr-review-title').textContent = (job.generated ? `${job.project?.name} · 새 자막 ${job.items.length}개`
      : `${job.project?.name} · 자막 ${job.subtitle_count}개 중 제안 ${job.items.length}건`)
      + (job.hook_end != null ? ` · 후킹 0~${sec(job.hook_end)}초` : '');
    renderFilters();
    renderItems();
  }
  function renderFilters() {
    const counts = {};
    for (const item of job.items) for (const c of item.categories) counts[c] = (counts[c] || 0) + 1;
    el('sr-filters').innerHTML = [`<button type="button" class="sr-chip${filter ? '' : ' on'}" data-filter="">전체 ${job.items.length}</button>`]
      .concat(Object.keys(LABELS).filter((k) => counts[k]).map((k) =>
        `<button type="button" class="sr-chip c-${k}${filter === k ? ' on' : ''}" data-filter="${k}">${LABELS[k]} ${counts[k]}</button>`)).join('');
  }
  function visible() { return job.items.filter((i) => !filter || i.categories.includes(filter)); }
  function renderItems() {
    const applied = job.status === 'applied';
    el('sr-items').innerHTML = visible().map((item) => {
      const c = choices.get(item.id);
      const cur = item.current;
      const time = cur ? `${sec(cur.start)}–${sec(cur.end)}` : '새 자막';
      const moved = cur && (Math.abs(cur.start - item.start) > 0.001 || Math.abs(cur.end - item.end) > 0.001);
      const newTime = item.delete ? '' : (moved || !cur ? `→ ${sec(item.start)}–${sec(item.end)}` : '');
      const badges = item.categories.map((k) => `<span class="sr-badge c-${k}">${LABELS[k] || k}</span>`).join('');
      const proposal = item.delete
        ? '<span class="sr-deleted">자막 삭제</span>'
        : `<input class="sr-text" data-id="${item.id}" value="${esc(c.text)}" ${applied ? 'disabled' : ''}>`;
      const playStart = Math.max(0, (cur ? Math.min(cur.start, item.start) : item.start) - 0.2);
      const playEnd = (cur ? Math.max(cur.end, item.end) : item.end) + 0.2;
      return `<div class="sr-item${c.accepted ? '' : ' off'}${item.needs_check ? ' check' : ''}" data-id="${item.id}">
        <label class="sr-pick"><input type="checkbox" data-id="${item.id}" ${c.accepted ? 'checked' : ''} ${applied ? 'disabled' : ''}></label>
        <div class="sr-time">${time}<small>${newTime}</small></div>
        <div class="sr-body">
          <div class="sr-line"><span class="sr-current">${cur ? esc(cur.text) : '—'}</span><span class="sr-arrow">→</span>${proposal}</div>
          <div class="sr-meta">${badges}<span class="sr-reason">${esc(item.reason)}</span></div>
          ${item.heard ? `<div class="sr-heard">들린 말: ${esc(item.heard)}</div>` : ''}
          <div class="sr-frame hidden" data-frame="${item.id}"></div>
        </div>
        <div class="sr-tools">
          <button type="button" class="ghost" data-play="${playStart.toFixed(2)},${playEnd.toFixed(2)}" title="이 구간 듣기">▶</button>
          <button type="button" class="ghost" data-show="${item.id}" data-t="${((item.start + item.end) / 2).toFixed(2)}" title="장면 보기">🖼</button>
        </div>
      </div>`;
    }).join('') || '<p class="hint">이 유형의 제안이 없습니다.</p>';
    for (const item of visible()) if (item.needs_check) showFrame(item.id, (item.start + item.end) / 2);
    updateCount();
  }
  function updateCount() {
    const n = job.items.filter((i) => choices.get(i.id)?.accepted).length;
    el('sr-selected').textContent = `${n}건 선택`;
    el('sr-apply').disabled = job.status !== 'ready' || !n;
  }
  function showFrame(id, t) {
    const box = document.querySelector(`[data-frame="${id}"]`);
    if (!box) return;
    box.classList.remove('hidden');
    if (!box.firstChild) box.innerHTML = `<img alt="장면" loading="lazy" src="/api/subtitle-review/jobs/${job.id}/frame?t=${t.toFixed(2)}">`;
  }
  let player = null;
  function play(range) {
    const [a, b] = range.split(',');
    if (player) player.pause();
    player = new Audio(`/api/subtitle-review/jobs/${job.id}/clip?start=${a}&end=${b}`);
    player.play().catch((e) => notify('재생 실패: ' + e.message, true));
  }
  function renderResult() {
    const box = el('sr-result');
    const r = job.result;
    box.classList.toggle('hidden', !r);
    if (!r) return;
    const s = r.summary || {};
    const parts = [['edit', '텍스트 수정'], ['retime', '시간 조정'], ['split', '분할'], ['delete', '삭제'], ['add', '추가'], ['move', '트랙 이동'], ['style', '스타일']]
      .filter(([k]) => s[k]).map(([k, label]) => `${label} ${s[k]}`).join(' · ');
    box.innerHTML = `<h3>✅ CapCut 프로젝트에 적용했습니다</h3><p>${esc(parts || '변경 없음')}</p>
      <p class="hint">백업: <code>${esc(r.backup)}</code><br>CapCut에서 프로젝트를 열어 확인해주세요. 되돌리려면 CapCut을 종료한 상태에서 백업 폴더의 파일을 원래 위치(root → 프로젝트 폴더, timeline → Timelines/…)에 덮어쓰세요.</p>`;
  }
  async function apply() {
    const items = job.items.map((i) => ({ id: i.id, ...choices.get(i.id) }));
    const n = items.filter((i) => i.accepted).length;
    if (!confirm(`선택한 ${n}건을 「${job.project?.name}」 프로젝트에 적용할까요?\nCapCut이 완전히 종료되어 있어야 합니다.`)) return;
    el('sr-apply').disabled = true;
    try {
      const data = await call('POST', `/api/subtitle-review/jobs/${job.id}/apply`, { items });
      job = data.job;
      render();
      notify('CapCut 프로젝트에 적용했습니다');
    } catch (e) {
      notify(e.message, true);
      updateCount();
    }
  }

  // ---- 이벤트 ------------------------------------------------------------------------------------
  function init() {
    if (started) return;
    started = true;
    el('sr-settings-save').addEventListener('click', saveSettings);
    el('sr-settings-reset').addEventListener('click', () => fillSettings(defaults));
    el('sr-refresh').addEventListener('click', loadProjects);
    el('sr-start').addEventListener('click', start);
    el('sr-cancel').addEventListener('click', cancel);
    el('sr-apply').addEventListener('click', apply);
    el('sr-history').addEventListener('change', (e) => e.target.value && open(e.target.value));
    el('sr-filters').addEventListener('click', (e) => {
      const b = e.target.closest('[data-filter]');
      if (b) { filter = b.dataset.filter; renderFilters(); renderItems(); }
    });
    const bulk = (on) => { for (const i of visible()) choices.get(i.id).accepted = on; renderItems(); };
    el('sr-all').addEventListener('click', () => bulk(true));
    el('sr-none').addEventListener('click', () => bulk(false));
    el('sr-items').addEventListener('change', (e) => {
      if (e.target.matches('input[type=checkbox][data-id]')) {
        choices.get(e.target.dataset.id).accepted = e.target.checked;
        e.target.closest('.sr-item').classList.toggle('off', !e.target.checked);
        updateCount();
      }
    });
    el('sr-items').addEventListener('input', (e) => {
      if (e.target.matches('.sr-text')) choices.get(e.target.dataset.id).text = e.target.value;
    });
    el('sr-items').addEventListener('click', (e) => {
      const p = e.target.closest('[data-play]');
      if (p) return play(p.dataset.play);
      const s = e.target.closest('[data-show]');
      if (s) showFrame(s.dataset.show, Number(s.dataset.t));
    });
    loadSettings().catch((e) => notify(e.message, true)).finally(loadProjects);
    loadHistory();
    let saved = null;
    try { saved = localStorage.getItem(JOB_KEY); } catch {}
    if (saved) open(saved);
  }
  document.addEventListener('helper:tool', (e) => { if (e.detail === 'subtitles') init(); });
  if (location.hash === '#subtitles') document.addEventListener('DOMContentLoaded', init);
})();
