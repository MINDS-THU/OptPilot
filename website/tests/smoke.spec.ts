import {expect, test, type Page, type Locator} from '@playwright/test';

async function reachWithTab(page: Page, target: Locator) {
  for (let i = 0; i < 35; i += 1) {
    await page.keyboard.press('Tab');
    if (await target.evaluate(element => element === document.activeElement)) return;
  }
  throw new Error('Primary control was not reachable with Tab');
}

for (const locale of [
  {prefix: '', lang: 'en', title: 'Optimize decisions in complex systems',
    method: 'How OptPilot works', start: 'Start with Core', download: 'Download Desktop',
    reference: 'Read the definition reference', navigationReference: 'Documentation',
    scope: 'Test alternatives in OptPilot and see how each one affects the system as a whole.',
    map: 'How one decision affects the rest of a system',
    systems: ['Transit', 'Power grids', 'Warehousing', 'Cloud services'],
    causes: [/approaching bus/, /morning peak/, /incoming trucks/, /training jobs/],
    effects: [/cross street/, /after sunset/, /last truck/, /users may wait longer/],
    walkthrough: 'Watch the full walkthrough', explanation: 'A scripted local agent runs the fab comparison. The other two projects use saved experiments.',
    model: 'The versions behind a measurement', measurement: 'Saved measurement',
    types: ['Environment Interface', 'Environment', 'Task', 'Task Instance', 'Candidate', 'Evaluation'],
    scenes: 'Example projects', explore: 'Browse the project gallery', sceneGuide: /example/i,
    sceneNames: ['Wafer Fab', 'Automated Chemistry Lab', 'Three-floor Machining & Assembly Plant'],
    sceneEvidence: [/95 lots/, /passed a separate simulation check/, /22 lots/]},
  {prefix: 'zh-CN/', lang: 'zh-CN', title: '优化复杂系统中的决策',
    method: '了解工作原理', start: '开始使用 Core', download: '下载桌面客户端',
    reference: '查阅定义规范（英文）', navigationReference: '文档',
    scope: '用 OptPilot 比较不同方案，看看哪些环节省了时间，哪些环节多了成本。',
    map: '一个决定会影响哪些环节',
    systems: ['城市交通', '电力系统', '仓储物流', '云服务'],
    causes: [/公交车多留几秒绿灯/, /早高峰/, /优先靠台/, /启动更多模型训练任务/],
    effects: [/横向道路/, /太阳下山/, /最后一班车/, /用户可能要等更久/],
    walkthrough: '观看完整演示', explanation: '本地演示助手按预设对话运行晶圆厂试算。',
    model: '一次测量背后的定义版本', measurement: '已保存的测量',
    types: ['环境接口', '环境', '任务', '任务实例', '方案', '评测'],
    scenes: '示例项目', explore: '查看全部示例', sceneGuide: /案例项目/,
    sceneNames: ['晶圆厂', '自动化学实验室', '三层机加装配厂'],
    sceneEvidence: [/95 批/, /通过独立仿真复核/, /22 批/]},
]) {
  test(`${locale.lang}: simulation gallery loads and reflows`, async ({page, isMobile}, info) => {
    await page.goto(locale.prefix);
    const gallery = page.getByRole('region', {name: locale.scenes});
    const choices = gallery.getByRole('button');
    const images = choices.locator('img');
    const video = gallery.locator('video');
    const demos = ['wafer-fab', 'automated-lab', 'three-floor-factory'];
    await expect(page.locator('html')).toHaveAttribute('data-has-hydrated', 'true');
    await expect(video).toHaveAttribute('preload', 'none');
    await expect(video).toHaveAttribute('controls', '');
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
      const choice = choices.nth(index);
      await expect(choice).toContainText(locale.sceneNames[index]);
      await choice.click();
      await expect(choice).toHaveAttribute('aria-pressed', 'true');
      await expect(video).toHaveAccessibleName(locale.sceneNames[index]);
      const asset = `/OptPilot/${locale.prefix}media/demos/${locale.lang}/${demos[index]}`;
      await expect(video).toHaveAttribute('src', asset + '.mp4');
      await expect(video).toHaveAttribute('poster', asset + '.jpg');
      const track = video.locator('track');
      await expect(track).toHaveAttribute('src', asset + '.vtt');
      await expect(track).toHaveAttribute('srclang', locale.lang);
      await expect(track).not.toHaveAttribute('default', '');
      const captions = await page.request.get(asset + '.vtt');
      expect(await captions.text()).toMatch(/^WEBVTT/);
      await video.evaluate(async el => {
        const poster = new Image();
        poster.src = (el as HTMLVideoElement).poster;
        await poster.decode();
      });
    }
    const boxes = await choices.evaluateAll(elements => elements.map(element => {
      const {x, y, width, height} = element.getBoundingClientRect();
      return {x, y, width, height};
    }));
    for (const [index, box] of boxes.entries()) {
      if (index === 0) continue;
      const previous = boxes[index - 1];
      expect(box.x).toBeCloseTo(previous.x);
      expect(box.y).toBeGreaterThan(previous.y + previous.height);
    }
    const bounds = await video.boundingBox();
    if (isMobile) expect(bounds!.y + bounds!.height).toBeLessThan(boxes[0].y);
    else expect(bounds!.x + bounds!.width).toBeLessThan(boxes[0].x);
    expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(await page.evaluate(() => window.innerWidth + 1));
    await gallery.getByRole('link', {name: new RegExp(locale.explore)}).click();
    await expect(page).toHaveURL(new RegExp(`/OptPilot/${locale.prefix}docs/scenes/?$`));
    await expect(page.getByRole('heading', {level: 1, name: locale.sceneGuide})).toBeVisible();
    await expect(page.locator('article #recorded-runs')).toBeVisible();
    if (locale.lang === 'en') await expect(page.locator('article')).not.toContainText(/\p{Script=Han}/u);
    const caseIds = ['wafer-fab', 'automated-lab', 'machining-plant'];
    for (const [index, filename] of filenames.entries()) {
      const url = `/OptPilot/${locale.prefix}media/scenes/${filename}.webp`;
      const project = page.getByRole('region', {name: locale.sceneNames[index], exact: true});
      await expect(page.locator(`#${caseIds[index]}`)).toHaveText(locale.sceneNames[index]);
      await expect(project).toContainText(locale.sceneEvidence[index]);
      await expect(project.locator('a[href*="?demo="]')).toHaveAttribute('href',
        `/OptPilot/${locale.prefix}?demo=${demos[index]}#example-projects`);
      const fullSize = project.locator(`a[href="${url}"]`);
      await expect(fullSize.getByRole('img')).toHaveCount(1);
      await fullSize.scrollIntoViewIfNeeded();
      await expect.poll(() => fullSize.getByRole('img').evaluate(image => (image as HTMLImageElement).naturalWidth)).toBe(1600);
    }
    const lab = page.getByRole('region', {name: locale.sceneNames[1], exact: true});
    await lab.locator('a[href*="?demo="]').click();
    await expect(video).toHaveAccessibleName(locale.sceneNames[1]);
    await expect(video).toBeInViewport();
    await page.goBack();
    const labProof = lab.locator('a[href="/OptPilot/reference/evidence/#trace-a-desktop-score-to-a-measurement"]');
    await labProof.click();
    await expect(page).toHaveURL(/\/OptPilot\/reference\/evidence\/#trace-a-desktop-score-to-a-measurement$/);
    const comparison = page.getByRole('img', {name: /Desktop paired replay/});
    await comparison.scrollIntoViewIfNeeded();
    await expect.poll(() => comparison.evaluate(image => (image as HTMLImageElement).naturalWidth)).toBeGreaterThan(0);
    await page.goBack();
    await expect(page.locator('article video')).toHaveCount(0);
    const viewport = page.viewportSize()!;
    expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(viewport.width + 1);
    await page.evaluate(() => window.scrollTo({top: 0, behavior: 'instant'}));
    await page.screenshot({path: info.outputPath('project-gallery.png'), fullPage: true});
    await page.locator(`article a[href$="/${filenames[0]}.webp"]`).click();
    await expect(page).toHaveURL(new RegExp(`/${filenames[0]}\\.webp$`));
  });

  test(`${locale.lang}: scope is visible before the project gallery`, async ({page}, info) => {
    await page.emulateMedia({reducedMotion: 'reduce'});
    await page.goto(locale.prefix);
    await expect(page.locator('html')).toHaveAttribute('lang', locale.lang);
    const hero = page.getByRole('region', {name: locale.title});
    await expect(hero.getByRole('heading', {level: 1, name: locale.title})).toBeVisible();
    const diagram = hero.getByRole('figure', {name: locale.map});
    await expect(diagram.getByRole('tab')).toHaveText(locale.systems);
    await expect(diagram.getByRole('tab').first()).toHaveAttribute('aria-selected', 'true');
    await expect(diagram.getByRole('tabpanel').getByRole('listitem')).toHaveCount(2);
    const sections = await page.locator('main > section[id]').evaluateAll(nodes => nodes.map(node => node.id));
    expect(sections).toEqual(['example-projects', 'definition-model', 'walkthrough']);
    await expect(hero.getByText(locale.scope)).toBeVisible();
    await expect(page.locator('main').getByRole('table')).toHaveCount(0);
    await expect(page.locator('main')).not.toContainText(/BM25|which dispatch rule handles the same shift|同样一个班次/i);
    const viewport = page.viewportSize();
    const figureBounds = await diagram.boundingBox();
    expect(figureBounds!.y).toBeLessThan(viewport!.height);
    expect(figureBounds!.x + figureBounds!.width).toBeLessThanOrEqual(viewport!.width + 1);
    expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(await page.evaluate(() => window.innerWidth + 1));
    for (const image of await page.getByRole('region', {name: locale.scenes}).locator('button img').all()) {
      await image.scrollIntoViewIfNeeded();
      await expect.poll(() => image.evaluate(element => (element as HTMLImageElement).naturalWidth)).toBeGreaterThan(0);
    }
    await page.evaluate(() => window.scrollTo({top: 0, behavior: 'instant'}));
    await page.screenshot({path: info.outputPath('opening.png')});
    await page.screenshot({path: info.outputPath('scope.png'), fullPage: true});
  });

  test(`${locale.lang}: industry examples show how one change affects other users of a shared resource`, async ({page}) => {
    await page.goto(locale.prefix);
    await expect(page.locator('html')).toHaveAttribute('data-has-hydrated', 'true');
    const diagram = page.getByRole('figure', {name: locale.map});
    const tabs = diagram.getByRole('tab');
    const active = diagram.getByRole('tabpanel');
    await reachWithTab(page, tabs.first());
    await expect(tabs.first()).toHaveCSS('outline-width', '2px');
    for (const [index, cause] of locale.causes.entries()) {
      if (index > 0) await page.keyboard.press('ArrowRight');
      await expect(tabs.nth(index)).toBeFocused();
      await expect(tabs.nth(index)).toHaveAttribute('aria-selected', 'true');
      await expect(active).toHaveAccessibleName(locale.systems[index]);
      await expect(active).toContainText(cause);
      await expect(active.getByRole('list')).toContainText(locale.effects[index]);
    }
    await page.keyboard.press('Home');
    await expect(tabs.first()).toBeFocused();
    await tabs.nth(2).click();
    await expect(tabs.nth(2)).toHaveAttribute('aria-selected', 'true');
    await page.locator('html').evaluate(html => html.setAttribute('data-theme', 'dark'));
    await expect(active).toBeVisible();
    expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(await page.evaluate(() => window.innerWidth + 1));
  });

  test(`${locale.lang}: opens the full walkthrough in the site language`, async ({page}) => {
    await page.goto(locale.prefix);
    await page.getByRole('link', {name: locale.walkthrough}).click();
    await expect(page).toHaveURL(/#walkthrough$/);
    const walkthrough = page.locator('#walkthrough');
    const video = walkthrough.locator('video');
    await expect(video).toBeInViewport();
    await expect(walkthrough).toContainText('SimCraft');
    await expect(walkthrough).toContainText(locale.explanation);
    const asset = `/OptPilot/${locale.prefix}media/demos/${locale.lang}/walkthrough`;
    await expect(video).toHaveAttribute('src', asset + '.mp4');
    await expect(video).toHaveAttribute('poster', asset + '.jpg');
    await expect(video.locator('track')).toHaveAttribute('src', asset + '.vtt');
    await expect(video.locator('track')).toHaveAttribute('srclang', locale.lang);
    const captions = await page.request.get(asset + '.vtt');
    expect(await captions.text()).toMatch(/^WEBVTT/);
    await video.evaluate(async el => {
      const poster = new Image();
      poster.src = (el as HTMLVideoElement).poster;
      await poster.decode();
    });

    const model = page.locator('#definition-model').getByRole('figure', {name: new RegExp(locale.model)});
    for (const label of [...locale.types, locale.measurement]) {
      await expect(model.getByText(label, {exact: true})).toBeVisible();
    }
  });

  test(`${locale.lang}: product routes and technical reference stay reachable`, async ({page, isMobile}) => {
    const errors: string[] = [];
    page.on('pageerror', error => errors.push(error.message));
    await page.goto(locale.prefix);
    await expect(page.locator('html')).toHaveAttribute('data-has-hydrated', 'true');
    const main = page.getByRole('main');
    const guide = main.getByRole('link', {name: locale.method});
    await guide.click();
    await expect(page).toHaveURL(new RegExp(`/OptPilot/${locale.prefix}docs/intro/?$`));
    await expect(page.locator('article').getByRole('heading', {level: 1})).toBeVisible();
    await page.goBack();
    const start = main.getByRole('link', {name: locale.start});
    await start.click();
    await expect(page).toHaveURL(new RegExp(`/OptPilot/${locale.prefix}docs/start/?#run-a-comparison-with-core$`));
    const article = page.locator('article');
    await expect(article.locator('#run-a-comparison-with-core')).toBeInViewport();
    await expect(article.getByRole('heading', {level: 1})).toBeVisible();
    await expect(article).not.toContainText(/BM25/i);
    const walkthrough = article.locator('a[href$="/#walkthrough"]').first();
    await walkthrough.click();
    await expect(page.locator('#walkthrough video')).toBeInViewport();

    await page.goto(locale.prefix);
    const reference = main.getByRole('link', {name: locale.reference});
    await expect(reference).toHaveAttribute('href', '/OptPilot/reference/definition-contracts/');
    await reference.click();
    await expect(page).toHaveURL(/\/OptPilot\/reference\/definition-contracts\/$/);
    await expect(page.getByRole('heading', {level: 1})).toBeVisible();
    expect(page.context().pages()).toHaveLength(1);

    await page.goto(locale.prefix);
    await main.getByRole('link', {name: locale.download}).click();
    await expect(page).toHaveURL(new RegExp(`/OptPilot/${locale.prefix}docs/demo/?$`));
    await expect(article).toContainText('SHA256SUMS.txt');
    await expect(page.locator('article a[href="https://github.com/MINDS-THU/OptPilot/releases/latest"]')).toBeVisible();
    expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(await page.evaluate(() => window.innerWidth + 1));
    expect(errors).toEqual([]);

    if (isMobile) {
      await page.locator('.navbar__toggle').click();
    }
    const navbar = page.locator(isMobile ? '.navbar-sidebar' : '.navbar__inner');
    const manual = navbar.getByRole('link', {name: locale.navigationReference, exact: true});
    await expect(manual).toHaveAttribute('href', '/OptPilot/reference/');
    await manual.click();
    await expect(page).toHaveURL(/\/OptPilot\/reference\/$/);
    await expect(page.getByRole('heading', {level: 1, name: 'OptPilot Core'})).toBeVisible();
    expect(page.context().pages()).toHaveLength(1);
  });

  test(`${locale.lang}: archived technical evidence and runtime guide are valid`, async ({page}) => {
    await page.goto(`${locale.prefix}blog/frozen-dispatch-review/`);
    const article = page.locator('article');
    await expect(page.locator('html')).toHaveAttribute('lang', locale.lang);
    await expect(article).toContainText('230837801358850');
    await expect(article).toContainText('experiment version-file');
    for (const [weight, values] of [['35', ['35','16','13','50','213']], ['15', ['15','27','25','39','387']]] as const) {
      const row = article.getByRole('row').filter({has: page.getByRole('cell', {name: weight, exact: true})});
      await expect(row.getByRole('cell')).toHaveText([...values]);
    }
    await page.goto(`${locale.prefix}docs/interactive-evaluation/`);
    await expect(page.locator('html')).toHaveAttribute('lang', locale.lang);
    await expect(article).toContainText('0.2.0a1');
    await expect(article).toContainText('queue_tick');
    await expect(article).toContainText('measurement_ids');
  });
}

test('language selection preserves the current guide and the reference stays reachable', async ({page, isMobile}) => {
  await page.goto('docs/start');
  await expect(page.locator('html')).toHaveAttribute('data-has-hydrated', 'true');
  await chooseChinese(page, isMobile);
  await expect(page).toHaveURL(/\/OptPilot\/zh-CN\/docs\/start\/?$/);
  await expect(page.locator('html')).toHaveAttribute('lang', 'zh-CN');
  await expect(page.locator('article').getByRole('heading', {level: 1})).toBeVisible();
  const definition = page.locator('article a[href="/OptPilot/reference/definition-contracts/#starting-a-project"]');
  await definition.click();
  await expect(page).toHaveURL(/\/OptPilot\/reference\/definition-contracts\/#starting-a-project$/);
  await expect(page.locator('#starting-a-project')).toBeVisible();
  await expect(page.locator('body')).toContainText('optpilot');
});

async function chooseChinese(page: Page, isMobile: boolean) {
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
}

test('switching site language keeps the selected demo and changes the recording', async ({page, isMobile}) => {
  await page.goto('./#example-projects');
  await expect(page.locator('html')).toHaveAttribute('data-has-hydrated', 'true');
  const gallery = page.locator('#example-projects');
  await gallery.getByRole('button', {name: /Automated Chemistry Lab/}).click();
  await expect(gallery.locator('video')).toBeInViewport();
  const video = gallery.locator('video');
  await expect(video).toHaveAttribute('src', /demos\/en\/automated-lab\.mp4$/);
  await chooseChinese(page, isMobile);
  await expect(video).toHaveAttribute('src', /demos\/zh-CN\/automated-lab\.mp4$/);
  await expect(video).toHaveAccessibleName('自动化学实验室');
  await expect(video).toBeInViewport();
  await expect(video.locator('track')).toHaveAttribute('srclang', 'zh-CN');
});
