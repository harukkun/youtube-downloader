// Run tests/recipe_compressor_browser_fixture.py first. No real AI or Internet requests.
const { chromium } = require('playwright');
const assert = require('node:assert/strict');

const base = process.env.RECIPE_COMPRESSOR_FIXTURE_URL || 'http://127.0.0.1:8881';

(async () => {
  const browser = await chromium.launch({ channel: 'chrome', headless: true });
  const errors = [];
  const context = await browser.newContext({ viewport: { width: 1400, height: 1050 } });
  const page = await context.newPage();
  page.on('pageerror', err => errors.push(err.message));
  page.setDefaultTimeout(20000);

  await page.goto(`${base}/recipe-compressor`);

  // 1. Project title input must sit directly above YouTube URL input in DOM geometry
  const titleBox = await page.locator('#rcProjectTitle').boundingBox();
  const urlBox = await page.locator('#rcUrl').boundingBox();
  assert.ok(titleBox && urlBox, 'Both #rcProjectTitle and #rcUrl must be visible');
  assert.ok(titleBox.y < urlBox.y, `Expected #rcProjectTitle (y=${titleBox.y}) above #rcUrl (y=${urlBox.y})`);

  // 2. Submit URL + title and verify hook candidates, recipe candidates, recovered badge, and missing-item banner
  await page.locator('#rcProjectTitle').fill('참치 무조림 테스트');
  await page.locator('#rcUrl').fill('https://youtu.be/dQw4w9WgXcQ');
  await page.locator('#rcStart').click();

  await page.locator('#rcHooksList .rc-item').first().waitFor({ state: 'visible' });
  await page.locator('#rcRecipesList .rc-item').first().waitFor({ state: 'visible' });
  await page.waitForFunction(() => {
    const player = document.getElementById('rcPlayer');
    return player && !player.hidden && player.readyState >= 1;
  });

  const hookCount = await page.locator('#rcHooksList .rc-item').count();
  const recipeCountBefore = await page.locator('#rcRecipesList .rc-item').count();
  assert.ok(hookCount >= 2, `Expected >=2 hook candidates, got ${hookCount}`);
  assert.ok(recipeCountBefore >= 3, `Expected >=3 recipe candidates (including recovered), got ${recipeCountBefore}`);

  // Recovered badge and missing-item warning banner
  assert.ok((await page.locator('#rcRecipesList').innerText()).includes('참고 복구'));
  await page.locator('#rcMissingBox').waitFor({ state: 'visible' });
  assert.ok((await page.locator('#rcMissingBox').innerText()).includes('고춧가루 1T'));

  // Reference recipe collapsible details shows auto-fetched text
  await page.locator('#rcRefDetails summary').click();
  assert.ok((await page.locator('#rcRefText').inputValue()).includes('고춧가루 1T'));

  // 3. Play a segment in video preview player and verify enlarged preview width
  const playerBox = await page.locator('#rcPlayer').boundingBox();
  assert.ok(playerBox && playerBox.width >= 550, `Expected enlarged #rcPlayer width >= 550px, got ${playerBox?.width}`);
  await page.locator('#rcHooksList .rc-item button').filter({ hasText: '구간 재생' }).first().click();
  await page.waitForFunction(() => document.getElementById('rcPlayer').readyState >= 2);
  await page.locator('#rcPlayer').evaluate(v => v.pause());

  // 3b. Toggle all select/deselect and collapse/expand for 3-A (hooks) and 3-B (recipes)
  await page.locator('#rcHookToggleAll').click();
  await page.waitForFunction(() => document.getElementById('rcHookToggleAll').textContent === '전체 해제');
  assert.equal(await page.locator('#rcHooksList .rc-item input[type="checkbox"]:checked').count(), hookCount);
  await page.locator('#rcHookToggleAll').click();
  await page.waitForFunction(() => document.getElementById('rcHookToggleAll').textContent === '전체 선택');
  assert.equal(await page.locator('#rcHooksList .rc-item input[type="checkbox"]:checked').count(), 0);
  await page.locator('#rcHooksList .rc-item input[type="checkbox"]').first().check();
  await page.waitForFunction(() => document.querySelectorAll('#rcHooksList .rc-item input[type="checkbox"]:checked').length === 1);

  await page.locator('#rcHooksCollapse').click();
  assert.equal(await page.locator('#rcHooksBody').isVisible(), false);
  assert.equal(await page.locator('#rcHooksCollapse').getAttribute('aria-expanded'), 'false');
  assert.equal(await page.locator('#rcHooksCollapse').innerText(), '펼치기');
  await page.locator('#rcHooksCollapse').click();
  assert.equal(await page.locator('#rcHooksBody').isVisible(), true);
  assert.equal(await page.locator('#rcHooksCollapse').getAttribute('aria-expanded'), 'true');
  assert.equal(await page.locator('#rcHooksCollapse').innerText(), '접기');

  await page.locator('#rcRecipeToggleAll').click();
  await page.waitForFunction(() => document.getElementById('rcRecipeToggleAll').textContent === '전체 선택');
  assert.equal(await page.locator('#rcRecipesList .rc-item input[type="checkbox"]:checked').count(), 0);
  await page.locator('#rcRecipeToggleAll').click();
  await page.waitForFunction(() => document.getElementById('rcRecipeToggleAll').textContent === '전체 해제');
  assert.equal(await page.locator('#rcRecipesList .rc-item input[type="checkbox"]:checked').count(), recipeCountBefore);

  await page.locator('#rcRecipesCollapse').click();
  assert.equal(await page.locator('#rcRecipesBody').isVisible(), false);
  assert.equal(await page.locator('#rcRecipesCollapse').getAttribute('aria-expanded'), 'false');
  await page.locator('#rcRecipesCollapse').click();
  assert.equal(await page.locator('#rcRecipesBody').isVisible(), true);
  assert.equal(await page.locator('#rcRecipesCollapse').getAttribute('aria-expanded'), 'true');

  // 4. Add a manual range clip via UI (using M:SS.s format) -> added to recipe list and updates total duration without errors
  const recipeTotalBefore = await page.locator('#rcRecipeTotal').innerText();
  await page.locator('#rcManualStart').fill('0:02');
  await page.locator('#rcManualEnd').fill('0:03.5');
  await page.locator('#rcManualText').fill('수동 추가 양념 설명');
  await page.locator('#rcAddRecipe').click();

  await page.waitForFunction(
    prevCount => document.querySelectorAll('#rcRecipesList .rc-item').length === prevCount + 1,
    recipeCountBefore,
  );
  const recipeTotalAfter = await page.locator('#rcRecipeTotal').innerText();
  assert.notEqual(recipeTotalAfter, recipeTotalBefore, 'Expected #rcRecipeTotal to update after manual clip add');
  assert.ok((await page.locator('#rcRecipesList').innerText()).includes('수동 추가 양념 설명'));
  assert.equal(await page.locator('#rcError').isVisible(), false, 'Expected no error after adding manual clip');

  // 4b. Toggle second hook checkbox and adjust 0.1s timing via UI (verifying server round-trip & no overwrite)
  const hookTotalBefore = await page.locator('#rcHookTotal').innerText();
  await page.locator('#rcHooksList .rc-item input[type="checkbox"]').nth(1).check();
  await page.waitForFunction(
    prev => document.getElementById('rcHookTotal').textContent !== prev,
    hookTotalBefore,
  );
  const hookTotalBeforeTiming = await page.locator('#rcHookTotal').innerText();
  const firstHookEnd = page.locator('#rcHooksList .rc-item').first().locator('input.rc-time-input').nth(1);
  const parseClock = raw => {
    const parts = raw.trim().split(':').map(Number);
    return parts.length === 2 ? parts[0] * 60 + parts[1] : parts[0];
  };
  const formatClock = rawSeconds => {
    const totalTenths = Math.round(Number(rawSeconds) * 10);
    const tenths = totalTenths % 10;
    const totalSecs = Math.floor(totalTenths / 10);
    const mins = Math.floor(totalSecs / 60);
    const secs = String(totalSecs % 60).padStart(2, '0');
    return `${mins}:${secs}${tenths ? `.${tenths}` : ''}`;
  };
  const endBeforeRaw = await firstHookEnd.inputValue();
  assert.match(endBeforeRaw, /^\d+:\d{2}(?:\.\d)?$/);
  const endBefore = parseClock(endBeforeRaw);
  const adjustedEnd = (endBefore + 0.1).toFixed(1);
  const adjustedEndClock = formatClock(adjustedEnd);
  const timingRespPromise = page.waitForResponse(
    resp => resp.url().includes('/candidates') && resp.request().method() === 'POST' && resp.status() === 200,
  );
  await firstHookEnd.fill(adjustedEndClock);
  await firstHookEnd.dispatchEvent('change');
  const timingResp = await timingRespPromise;
  const timingBody = await timingResp.json();
  assert.equal(Number(timingBody.hooks[0].end).toFixed(1), adjustedEnd);
  await page.waitForFunction(
    prev => document.getElementById('rcHookTotal').textContent !== prev,
    hookTotalBeforeTiming,
  );

  // 4b-2. Empty timing input must be rejected (never silently coerced to 0)
  const firstHookStart = page.locator('#rcHooksList .rc-item').first().locator('input.rc-time-input').nth(0);
  const startBefore = await firstHookStart.inputValue();
  await firstHookStart.fill('');
  await firstHookStart.dispatchEvent('change');
  await page.locator('#rcError').waitFor({ state: 'visible' });
  assert.ok((await page.locator('#rcError').innerText()).includes('모두 입력'));
  await firstHookStart.fill(startBefore);
  await firstHookStart.dispatchEvent('change');
  await page.waitForFunction(() => document.getElementById('rcError').hidden);

  // 4b-3. Edit timing and immediately toggle a checkbox without waiting: timing edit must persist
  const adjustedEnd2 = (Number(adjustedEnd) + 0.1).toFixed(1);
  const adjustedEnd2Clock = formatClock(adjustedEnd2);
  await firstHookEnd.fill(adjustedEnd2Clock);
  await page.locator('#rcHooksList .rc-item input[type="checkbox"]').nth(1).uncheck();
  await page.waitForFunction(
    expected => {
      const el = document.querySelectorAll('#rcHooksList .rc-item')[0]?.querySelector('.rc-item-time');
      return el && el.textContent.includes(expected);
    },
    adjustedEnd2,
  );

  // 4c. Reference recipe re-check preserves manual clip
  await page.locator('#rcRefText').fill('무 300g, 참치캔 1개, 간장 2T, 고춧가루 1T, 대파 약간 (수정)');
  await page.locator('#rcRefRecheck').click();
  await page.waitForFunction(() => {
    const status = document.getElementById('rcStatus')?.textContent || '';
    const badge = document.getElementById('rcBadge')?.textContent || '';
    return status.includes('참고 레시피 대조 완료') && badge.includes('검토 준비 완료');
  });
  assert.ok((await page.locator('#rcRecipesList').innerText()).includes('수동 추가 양념 설명'));

  // 5. Edit #rcProjectTitle, toggle #rcIncludeSource, and immediately click #rcSubmit
  await page.locator('#rcIncludeSource').check();
  await page.locator('#rcProjectTitle').fill('참치 무조림 최종');
  await page.locator('#rcSubmit').click();
  await page.locator('#rcResults a[href*="/clips/"]').first().waitFor({ state: 'visible', timeout: 30000 });
  await page.locator('#rcResults a[href*="/zip"]').waitFor({ state: 'visible' });
  await page.locator('#rcResults a[href*="/source"]').waitFor({ state: 'visible' });
  await page.locator('#rcResults a[href*="/draft"]').waitFor({ state: 'visible' });
  await page.locator('#rcOpenCapcut').waitFor({ state: 'visible' });
  assert.equal(await page.locator('#rcError').isVisible(), false, 'Expected no 400 error after title edit + immediate submit');

  // Clicking CapCut open button displays returned project name message
  await page.locator('#rcOpenCapcut').click();
  await page.waitForFunction(() => {
    const el = document.getElementById('rcCapcutStatus');
    return el && el.textContent.includes('참치 무조림 최종');
  });

  // 5b. Set download path and verify clicking download saves to that path
  const os = require('node:os');
  const fs = require('node:fs');
  const path = require('node:path');
  const customDlDir = fs.mkdtempSync(path.join(os.tmpdir(), 'rc-dl-'));
  await page.locator('#rcDownloadDir').fill(customDlDir);
  await page.locator('#rcSaveDir').click();
  await page.waitForFunction(
    expected => (document.getElementById('rcDownloadDirMsg')?.textContent || '').includes(expected),
    customDlDir,
  );
  await page.locator('#rcResults a[href*="/zip"]').click();
  await page.waitForFunction(() => (document.getElementById('rcDownloadDirMsg')?.textContent || '').includes('저장 완료'));
  const savedFiles = fs.readdirSync(customDlDir);
  assert.ok(savedFiles.some(name => name.endsWith('_clips.zip')), `Expected saved zip in ${customDlDir}, got ${savedFiles}`);
  fs.rmSync(customDlDir, { recursive: true, force: true });

  // 6. Reload (?job= param) AND fresh navigation without ?job= (localStorage) both restore the active job
  await page.reload();
  await page.waitForFunction(
    expected => document.querySelectorAll('#rcRecipesList .rc-item').length === expected,
    recipeCountBefore + 1,
  );
  assert.equal(await page.locator('#rcProjectTitle').inputValue(), '참치 무조림 최종');
  assert.equal(await page.locator('#rcIncludeSource').isChecked(), true);
  await page.locator('#rcResults a[href*="/zip"]').waitFor({ state: 'visible' });
  await page.locator('#rcResults a[href*="/source"]').waitFor({ state: 'visible' });

  await page.goto(`${base}/recipe-compressor`);
  await page.waitForFunction(
    expected => document.querySelectorAll('#rcRecipesList .rc-item').length === expected,
    recipeCountBefore + 1,
  );
  assert.equal(await page.locator('#rcProjectTitle').inputValue(), '참치 무조림 최종');
  assert.equal(await page.locator('#rcIncludeSource').isChecked(), true);
  await page.locator('#rcResults a[href*="/zip"]').waitFor({ state: 'visible' });
  await page.locator('#rcResults a[href*="/source"]').waitFor({ state: 'visible' });

  // 7. Mobile viewport (390px) has zero horizontal overflow
  await page.setViewportSize({ width: 390, height: 844 });
  const noOverflow = await page.evaluate(
    () => document.documentElement.scrollWidth <= document.documentElement.clientWidth,
  );
  assert.equal(noOverflow, true, 'Expected zero horizontal overflow at 390px mobile viewport');

  assert.deepEqual(errors, [], `Unexpected page errors: ${errors.join('; ')}`);
  await browser.close();
  console.log('Recipe compressor browser flow passed');
})().catch(err => {
  console.error(err);
  process.exit(1);
});
