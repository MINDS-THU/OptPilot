import {expect, test, type Page, type Locator} from '@playwright/test';

async function reachWithTab(page: Page, target: Locator) {
  for (let i = 0; i < 35; i += 1) {
    await page.keyboard.press('Tab');
    if (await target.evaluate(element => element === document.activeElement)) return;
  }
  throw new Error('Primary control was not reachable with Tab');
}

for (const locale of [
  {prefix: '', lang: 'en', title: 'Did the new solution improve?', start: 'Run your first experiment', download: 'Download Desktop',
    scenes: 'Three simulation scenes', explore: 'Explore the scenes', sceneGuide: 'Simulation scenes',
    sceneNames: ['Wafer Fab', 'Automated Chemistry Lab', 'Three-floor Machining & Assembly Plant'],
    play: 'Watch the desktop demo', failure: 'The video could not play here.', open: 'Open the video file'},
  {prefix: 'zh-CN/', lang: 'zh-CN', title: '新方案改进了什么？', start: '运行第一个实验', download: '下载桌面客户端',
    scenes: '三个仿真场景', explore: '探索仿真场景', sceneGuide: '仿真场景',
    sceneNames: ['晶圆厂', '自动化学实验室', '三层机加装配厂'],
    play: '观看客户端演示', failure: '视频无法在此播放。', open: '打开视频文件'},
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
    await expect(page.locator('article')).toContainText('uv run optpilot demo');
    await page.locator('article a[href="#core-020"]').first().click();
    await expect(page).toHaveURL(new RegExp(`/OptPilot/${locale.prefix}docs/start/?#core-020$`));
    await expect(page.locator('article h3#core-020')).toBeVisible();
    await expect(page.locator('article')).toContainText('python -m pip install "optpilot==0.2.0"');
    await expect(page.locator('article')).toContainText('optpilot experiment detail first-search');
    await page.locator('article a[href$="/docs/demo/"]').first().click();
    await expect(page).toHaveURL(new RegExp(`/OptPilot/${locale.prefix}docs/demo/?$`));
    await expect(page.locator('article')).toContainText('SHA256SUMS.txt');
    await expect(page.locator('article a[href="https://github.com/MINDS-THU/OptPilot/releases/latest"]')).toBeVisible();
    const overflow = await page.evaluate(() => document.documentElement.scrollWidth > window.innerWidth + 1);
    expect(overflow).toBe(false);
    expect(errors).toEqual([]);
  });

  test(`${locale.lang}: keyboard playback failure offers a usable direct file`, async ({page}) => {
    await page.route('**/media/optpilot-desktop-demo.mp4', route => route.abort('failed'));
    await page.goto(locale.prefix);
    const play = page.getByRole('button', {name: locale.play, exact: true});
    await expect(play).toBeVisible();
    await reachWithTab(page, play);
    await page.keyboard.press('Enter');
    const failure = page.getByRole('status');
    await expect(failure).toContainText(locale.failure);
    const fallback = failure.getByRole('link', {name: locale.open});
    await expect(fallback).toHaveAttribute('href', `/OptPilot/${locale.prefix}media/optpilot-desktop-demo.mp4`);
    await expect(page.locator(`video track[srclang="${locale.lang}"]`)).toHaveAttribute('default', '');
    await reachWithTab(page, fallback);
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
  const link = page.locator('article a[href="https://minds-thu.github.io/OptPilot/reference/getting-started/"]');
  await expect(link).toBeVisible();
  // The combined artifact is tested locally without a network dependency.
  await page.goto('reference/getting-started/');
  await expect(page.getByRole('heading', {level: 1})).toBeVisible();
  await expect(page.locator('body')).toContainText('optpilot');
});
