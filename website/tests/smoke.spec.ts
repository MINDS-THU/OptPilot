import {expect, test, type Page, type Locator} from '@playwright/test';

async function reachWithTab(page: Page, target: Locator) {
  for (let i = 0; i < 35; i += 1) {
    await page.keyboard.press('Tab');
    if (await target.evaluate(element => element === document.activeElement)) return;
  }
  throw new Error('Primary control was not reachable with Tab');
}

for (const locale of [
  {prefix: '', lang: 'en', title: 'Compare decisions under fixed conditions', start: 'Run your first experiment', download: 'Download Desktop',
    scenes: 'Three simulation scenes', explore: 'Explore the scenes', sceneGuide: 'Simulation scenes',
    sceneNames: ['Wafer Fab', 'Automated Chemistry Lab', 'Three-floor Machining & Assembly Plant'],
    study: 'Which dispatch rule handles the same shift better?', compare: 'Compare runs', policy: 'Travel first',
    measured: 'From a score to the decisions that produced it', baseline: 'Balanced dispatch', evidence: 'Follow one recorded evaluation'},
  {prefix: 'zh-CN/', lang: 'zh-CN', title: '在相同条件下比较不同决策', start: '运行第一个实验', download: '下载桌面客户端',
    scenes: '三个仿真场景', explore: '探索仿真场景', sceneGuide: '仿真场景',
    sceneNames: ['晶圆厂', '自动化学实验室', '三层机加装配厂'],
    study: '同样一个班次，哪种派工规则表现更好？', compare: '查看试验', policy: '行程优先',
    measured: '从得分追到当时的决策', baseline: '均衡派车调梯', evidence: '沿着一条已保存的评测查看证据'},
]) {
  test(`${locale.lang}: simulation gallery loads and reflows`, async ({page, isMobile}) => {
    await page.goto(locale.prefix);
    const gallery = page.getByRole('region', {name: locale.scenes});
    const images = gallery.getByRole('img');
    const filenames = ['wafer-fab', 'automated-lab', 'asteria-factory'];
    await expect(images).toHaveCount(filenames.length);
    for (const [index, filename] of filenames.entries()) {
      const image = images.nth(index);
      await image.scrollIntoViewIfNeeded();
      await expect(image).toHaveAttribute('src', `/OptPilot/${locale.prefix}media/scenes/${filename}.webp`);
      await expect.poll(() => image.evaluate(element => {
        const picture = element as HTMLImageElement;
        return picture.complete && picture.naturalWidth / picture.naturalHeight === 16 / 9;
      })).toBe(true);
      await expect(gallery.getByRole('heading', {name: locale.sceneNames[index], exact: true})).toBeVisible();
    }
    const boxes = await images.evaluateAll(elements => elements.map(element => {
      const {x, y, width, height} = element.getBoundingClientRect();
      return {x, y, width, height};
    }));
    for (const [index, box] of boxes.entries()) {
      if (index === 0) continue;
      const previous = boxes[index - 1];
      if (isMobile) {
        expect(box.x).toBeCloseTo(previous.x);
        expect(box.y).toBeGreaterThan(previous.y + previous.height);
      } else {
        expect(box.y).toBeCloseTo(previous.y);
        expect(box.x).toBeGreaterThan(previous.x + previous.width);
      }
    }
    expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(await page.evaluate(() => window.innerWidth + 1));
    await gallery.getByRole('link', {name: new RegExp(locale.explore)}).click();
    await expect(page).toHaveURL(new RegExp(`/OptPilot/${locale.prefix}docs/scenes/?$`));
    await expect(page.getByRole('heading', {level: 1, name: locale.sceneGuide})).toBeVisible();
    for (const filename of filenames) {
      const url = `/OptPilot/${locale.prefix}media/scenes/${filename}.webp`;
      const fullSize = page.locator(`article a[href="${url}"]`);
      await expect(fullSize.getByRole('img')).toHaveCount(1);
    }
    await page.locator(`article a[href$="/${filenames[0]}.webp"]`).click();
    await expect(page).toHaveURL(new RegExp(`/${filenames[0]}\\.webp$`));
  });

  test(`${locale.lang}: receiving area clip can play on demand`, async ({page}) => {
    await page.goto(`${locale.prefix}docs/scenes/`);
    const clip = page.locator('article video[aria-describedby="forklift-clip-caption"]');
    const mediaBase = `/OptPilot/${locale.prefix}media/scenes/`;
    await expect(clip).toHaveAttribute('poster', `${mediaBase}forklifts-receiving.webp`);
    await expect(clip).toHaveAttribute('controls', '');
    await expect(clip).not.toHaveAttribute('autoplay', '');
    await expect(clip.locator('source[type="video/webm"]')).toHaveAttribute('src', `${mediaBase}forklifts-receiving.webm`);
    const fallback = page.locator('#forklift-clip-caption a');
    await expect(fallback).toHaveAttribute('href', `${mediaBase}forklifts-receiving.mp4`);
    const alternate = await page.request.get(`${mediaBase}forklifts-receiving.mp4`);
    expect(alternate.ok()).toBe(true);
    expect(alternate.headers()['content-type']).toBe('video/mp4');
    await expect(clip).toHaveJSProperty('paused', true);
    await expect(clip).toHaveJSProperty('currentTime', 0);
    await clip.scrollIntoViewIfNeeded();
    await clip.evaluate(async element => {
      const video = element as HTMLVideoElement;
      await video.play();
    });
    await expect.poll(() => clip.evaluate(element => (element as HTMLVideoElement).currentTime)).toBeGreaterThan(0.2);
    const duration = await clip.evaluate(element => {
      const video = element as HTMLVideoElement;
      video.pause();
      return video.duration;
    });
    expect(duration).toBeCloseTo(10.25, 0);
    const bounds = await clip.boundingBox();
    expect(bounds!.x + bounds!.width).toBeLessThanOrEqual(await page.evaluate(() => window.innerWidth + 1));

    const engineering = page.locator('article a[href$="/blog/forklift-turning"]');
    await engineering.click();
    await expect(page).toHaveURL(new RegExp(`/OptPilot/${locale.prefix}blog/forklift-turning/?$`));
    await expect(page.locator('html')).toHaveAttribute('lang', locale.lang);
    const article = page.locator('article');
    await expect(article).toContainText('32 Hz');
    await expect(article).toContainText(/23 (degrees|度)/);
    await expect(article.locator('a[href$="#receiving-area"]')).toHaveAttribute(
      'href', `/OptPilot/${locale.prefix}docs/scenes/#receiving-area`,
    );
  });

  test(`${locale.lang}: first-result and download routes work in the built site`, async ({page}) => {
    const errors: string[] = [];
    page.on('pageerror', error => errors.push(error.message));
    await page.goto(locale.prefix);
    await expect(page.locator('html')).toHaveAttribute('lang', locale.lang);
    await expect(page.getByRole('heading', {level: 1, name: locale.title})).toBeVisible();
    const download = page.getByRole('main').getByRole('link', {name: new RegExp(locale.download)}).first();
    await expect(download).toHaveAttribute('href', new RegExp(`^/OptPilot/${locale.prefix}docs/demo/?$`));
    const start = page.getByRole('main').getByRole('link', {name: locale.start});
    await reachWithTab(page, start);
    await page.keyboard.press('Enter');
    await expect(page).toHaveURL(new RegExp(`/OptPilot/${locale.prefix}docs/start/?$`));
    const article = page.locator('article');
    await expect(article).toContainText('compare-normal');
    await expect(article).toContainText('catalog/asteria_factory');
    await expect(article).not.toContainText(/BM25/i);
    await article.locator('a[href="#inspect-first-run"]').first().click();
    await expect(page).toHaveURL(new RegExp(`/OptPilot/${locale.prefix}docs/start/?#inspect-first-run$`));
    await expect(article.locator('h2#inspect-first-run')).toBeVisible();
    await expect(article).toContainText('optpilot experiment detail asteria-normal-01');
    await page.locator('article a[href$="/docs/demo/"]').first().click();
    await expect(page).toHaveURL(new RegExp(`/OptPilot/${locale.prefix}docs/demo/?$`));
    await expect(article).toContainText('OptPilot Desktop 0.3.0');
    await expect(article).toContainText('SHA256SUMS.txt');
    await expect(article).not.toContainText('0.2.0');
    await expect(page.locator('article a[href="https://github.com/MINDS-THU/OptPilot/releases/latest"]')).toBeVisible();
    const overflow = await page.evaluate(() => document.documentElement.scrollWidth > window.innerWidth + 1);
    expect(overflow).toBe(false);
    expect(errors).toEqual([]);
  });

  test(`${locale.lang}: advanced guides follow both experiment models`, async ({page}) => {
    await page.goto(`${locale.prefix}docs/start/#keep-going`);
    const article = page.locator('article');
    await article.locator('a[href$="/blog/frozen-dispatch-review"]').click();
    await expect(page).toHaveURL(new RegExp(`/OptPilot/${locale.prefix}blog/frozen-dispatch-review/?$`));
    await expect(page.locator('html')).toHaveAttribute('lang', locale.lang);
    await expect(article).toContainText('230837801358850');
    await expect(article).toContainText('experiment version-file');
    for (const [weight, values] of [['35', ['35','16','13','50','213']], ['15', ['15','27','25','39','387']]] as const) {
      const row = article.getByRole('row').filter({has: page.getByRole('cell', {name: weight, exact: true})});
      await expect(row.getByRole('cell')).toHaveText([...values]);
    }
    await page.goBack();
    await article.locator('a[href$="/docs/interactive-evaluation"]').click();
    await expect(page).toHaveURL(new RegExp(`/OptPilot/${locale.prefix}docs/interactive-evaluation/?$`));
    await expect(page.locator('html')).toHaveAttribute('lang', locale.lang);
    await expect(article).toContainText('0.2.0a1');
    await expect(article).toContainText('queue_tick');
    await expect(article).toContainText('measurement_ids');
    await expect(article.locator('a[href$="#run-the-interactive-evaluation"]')).toBeVisible();
  });

  test(`${locale.lang}: dispatch evidence switches between matched seeds`, async ({page}) => {
    await page.goto(locale.prefix);
    const study = page.getByRole('region', {name: locale.study});
    const table = study.getByRole('table');
    const policy = table.getByRole('row').filter({has: page.getByRole('rowheader', {name: locale.policy, exact: true})});
    const shipped = policy.getByRole('cell').nth(0);
    await expect(table.getByRole('rowheader')).toHaveCount(3);
    await expect(shipped).toContainText('19.2');
    await expect(shipped).toContainText('5–33');
    const compare = study.getByRole('combobox', {name: locale.compare});
    await expect(page.locator('html')).toHaveAttribute('data-has-hydrated', 'true');
    await reachWithTab(page, compare);
    await expect(compare).toHaveCSS('outline-width', '2px');
    // Keep keyboard focus coverage separate from the OS-native select popup.
    await compare.selectOption('4');
    await expect(compare).toHaveValue('4');
    await expect(table.locator('caption')).toContainText('129573599566127');
    await expect(shipped).toHaveText('5');
    await expect(policy.getByRole('cell').nth(1)).toHaveText('100%');
    await expect(policy.getByRole('cell').nth(2)).toHaveText('63');
    await expect(compare).toBeFocused();
    const bounds = await table.boundingBox();
    expect(bounds!.x + bounds!.width).toBeLessThanOrEqual(await page.evaluate(() => window.innerWidth + 1));
    await expect(page.locator('main')).not.toContainText(/BM25/i);
  });

  test(`${locale.lang}: Desktop evidence links a measured example to its documentation`, async ({page}) => {
    await page.goto(locale.prefix);
    const measurement = page.getByRole('region', {name: locale.measured});
    const table = measurement.getByRole('table');
    await expect(table.locator('caption')).toContainText('42');
    const baseline = table.getByRole('row').filter({has: page.getByRole('rowheader', {name: locale.baseline, exact: true})});
    await expect(baseline.getByRole('cell')).toHaveText(['22', '16', '6']);
    const evidence = measurement.getByRole('link', {name: new RegExp(locale.evidence)});
    await expect(evidence).toHaveAttribute('href', 'https://minds-thu.github.io/OptPilot/reference/evidence/#trace-a-desktop-score-to-a-measurement');
    const bounds = await table.boundingBox();
    expect(bounds!.x + bounds!.width).toBeLessThanOrEqual(await page.evaluate(() => window.innerWidth + 1));
    await page.goto('reference/evidence/#trace-a-desktop-score-to-a-measurement');
    await expect(page.locator('h2#trace-a-desktop-score-to-a-measurement')).toBeVisible();
    const reference = page.locator('article');
    const balancedRow = reference.getByRole('row').filter({hasText: 'Balanced dispatch and lift scheduling'});
    await expect(balancedRow.getByRole('cell')).toHaveText(['Balanced dispatch and lift scheduling', '22', '16', '6', 'Yes']);
    await expect(reference.getByText('sequence_lifts', {exact: true})).toBeVisible();
  });
}

test('language selection preserves the current guide and the reference stays reachable', async ({page, isMobile}) => {
  await page.goto('docs/start');
  await expect(page.locator('html')).toHaveAttribute('data-has-hydrated', 'true');
  if (isMobile) {
    await page.getByRole('button', {name: 'Toggle navigation bar'}).click();
    await expect(page.locator('.navbar-sidebar')).toHaveCSS('transform', 'matrix(1, 0, 0, 1, 0, 0)');
    const secondary = page.locator('.navbar-sidebar__items--show-secondary');
    if (await secondary.count()) await page.getByRole('button', {name: '← Back to main menu'}).click();
    const languageMenu = page.locator('li').filter({has: page.getByRole('button', {name: 'Languages', exact: true})});
    const toggle = languageMenu.getByRole('button', {name: /^(Expand|Collapse) the dropdown$/});
    await expect(toggle).toBeVisible();
    await expect(toggle).toBeInViewport({ratio: 1});
    if (await toggle.getAttribute('aria-expanded') === 'false') await toggle.click();
    await expect(toggle).toHaveAttribute('aria-expanded', 'true');
  } else {
    await page.getByRole('button', {name: 'English'}).click();
  }
  const chinese = page.getByRole('link', {name: '中文', exact: true}).filter({visible: true});
  await expect(chinese).toBeInViewport({ratio: 1});
  await chinese.click();
  await expect(page).toHaveURL(/\/OptPilot\/zh-CN\/docs\/start\/?$/);
  await expect(page.locator('html')).toHaveAttribute('lang', 'zh-CN');
  const link = page.locator('article a[href="https://minds-thu.github.io/OptPilot/reference/case-study-asteria/"]');
  await expect(link).toBeVisible();
  // The combined artifact is tested locally without a network dependency.
  await page.goto('reference/case-study-asteria/');
  await expect(page.getByRole('heading', {level: 1})).toBeVisible();
  await expect(page.locator('body')).toContainText('optpilot');
});
