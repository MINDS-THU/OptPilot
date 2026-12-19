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
    agents: 'Agent systems', power: 'Power systems', network: 'Communication networks', production: 'Production systems',
    structure: 'Structure', operations: 'Operations', execution: 'Execution',
    agentsChoice: 'Tool access and workflow', powerChoice: 'Grid topology and storage',
    powerExecution: 'Power setpoints and response',
    scopeNote: 'Projects supply the system model and evaluation method.',
    model: 'The versions behind a measurement', measurement: 'Saved measurement',
    scenes: 'Example projects', explore: 'Browse the project gallery', sceneGuide: /simulation|example/i,
    sceneNames: ['Wafer Fab', 'Automated Chemistry Lab', 'Three-floor Machining & Assembly Plant']},
  {prefix: 'zh-CN/', lang: 'zh-CN', title: '优化复杂系统中的决策',
    method: '了解工作原理', start: '开始使用 Core', download: '下载桌面客户端',
    reference: '查阅定义规范（英文）', navigationReference: '文档',
    agents: '智能体系统', power: '电力系统', network: '通信网络', production: '生产系统',
    structure: '结构', operations: '运行', execution: '执行',
    agentsChoice: '工具权限与工作流', powerChoice: '电网拓扑与储能配置',
    powerExecution: '功率设定值与响应',
    scopeNote: '系统模型和评测方法由各个项目提供。',
    model: '一次测量背后的定义版本', measurement: '已保存的测量',
    scenes: '示例项目', explore: '查看全部示例', sceneGuide: /仿真|示例/,
    sceneNames: ['晶圆厂', '自动化学实验室', '三层机加装配厂']},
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

  test(`${locale.lang}: scope is visible before the project gallery`, async ({page}, info) => {
    await page.emulateMedia({reducedMotion: 'reduce'});
    await page.goto(locale.prefix);
    await expect(page.locator('html')).toHaveAttribute('lang', locale.lang);
    const hero = page.getByRole('region', {name: locale.title});
    await expect(hero.getByRole('heading', {level: 1, name: locale.title})).toBeVisible();
    const diagram = hero.getByRole('figure');
    const tabs = diagram.getByRole('tab');
    await expect(tabs).toHaveText([locale.agents, locale.power, locale.network, locale.production]);
    await expect(diagram.getByRole('tab', {name: locale.agents})).toHaveAttribute('aria-selected', 'true');
    const panel = diagram.getByRole('tabpanel');
    await expect(panel).toContainText(locale.agentsChoice);
    await expect(panel).toContainText(locale.structure);
    await expect(panel).toContainText(locale.operations);
    await expect(panel).toContainText(locale.execution);
    await expect(diagram.getByText(locale.scopeNote)).toBeVisible();
    await expect(hero.getByRole('img')).toHaveCount(0);
    await expect(page.locator('main').getByRole('table')).toHaveCount(0);
    await expect(page.locator('main')).not.toContainText(/BM25|which dispatch rule handles the same shift|同样一个班次/i);
    const viewport = page.viewportSize();
    const visibleLayer = await panel.getByRole('button', {name: new RegExp(locale.operations)}).boundingBox();
    expect(visibleLayer!.y).toBeLessThan(viewport!.height);
    expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(await page.evaluate(() => window.innerWidth + 1));
    for (const image of await page.getByRole('region', {name: locale.scenes}).getByRole('img').all()) {
      await image.scrollIntoViewIfNeeded();
      await expect.poll(() => image.evaluate(element => (element as HTMLImageElement).naturalWidth)).toBeGreaterThan(0);
    }
    await page.evaluate(() => window.scrollTo({top: 0, behavior: 'instant'}));
    await page.screenshot({path: info.outputPath('scope.png'), fullPage: true});
  });

  test(`${locale.lang}: model diagram supports mouse, touch and keyboard`, async ({page}) => {
    await page.goto(locale.prefix);
    await expect(page.locator('html')).toHaveAttribute('data-has-hydrated', 'true');
    const figure = page.locator('#decision-layers').getByRole('figure');
    const agentTab = figure.getByRole('tab', {name: locale.agents});
    await reachWithTab(page, agentTab);
    await expect(agentTab).toHaveCSS('outline-width', '2px');
    await page.keyboard.press('ArrowRight');
    const powerTab = figure.getByRole('tab', {name: locale.power});
    await expect(powerTab).toBeFocused();
    await expect(powerTab).toHaveAttribute('aria-selected', 'true');
    const panel = figure.getByRole('tabpanel');
    await expect(panel).toContainText(locale.powerChoice);
    const status = panel.getByRole('status');
    const oldDetail = await status.textContent();
    const execution = panel.getByRole('button', {name: new RegExp(locale.powerExecution)});
    await execution.click();
    await expect(execution).toHaveAttribute('aria-pressed', 'true');
    await expect(status).not.toHaveText(oldDetail!);
    await powerTab.focus();
    await page.keyboard.press('End');
    await expect(figure.getByRole('tab', {name: locale.production})).toBeFocused();
    await page.keyboard.press('Home');
    await expect(agentTab).toBeFocused();
    await expect(agentTab).toHaveAttribute('aria-selected', 'true');
    await expect(panel).toContainText(locale.agentsChoice);

    const model = page.locator('#definition-model').getByRole('figure', {name: new RegExp(locale.model)});
    for (const label of ['Environment Interface', 'Environment', 'Task', 'Task Instance', 'Candidate', 'Evaluation', locale.measurement]) {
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
    await reachWithTab(page, guide);
    await page.keyboard.press('Enter');
    await expect(page).toHaveURL(new RegExp(`/OptPilot/${locale.prefix}docs/intro/?$`));
    await expect(page.locator('article').getByRole('heading', {level: 1})).toBeVisible();
    await page.goBack();
    const start = main.getByRole('link', {name: locale.start});
    await start.click();
    await expect(page).toHaveURL(new RegExp(`/OptPilot/${locale.prefix}docs/start/?$`));
    const article = page.locator('article');
    await expect(article.getByRole('heading', {level: 1})).toBeVisible();
    await expect(article).not.toContainText(/BM25/i);
    const workflow = article.locator('a[href="/OptPilot/reference/agent-tool-workflow/"]');
    await expect(workflow).toBeVisible();
    await workflow.click();
    await expect(page).toHaveURL(/\/OptPilot\/reference\/agent-tool-workflow\/$/);
    await expect(page.getByRole('heading', {level: 1, name: 'Tool orchestration for a reporting agent'})).toBeVisible();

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
  await expect(page.locator('article').getByRole('heading', {level: 1})).toBeVisible();
  const definition = page.locator('article a[href="/OptPilot/reference/definition-contracts/#starting-a-project"]');
  await definition.click();
  await expect(page).toHaveURL(/\/OptPilot\/reference\/definition-contracts\/#starting-a-project$/);
  await expect(page.locator('#starting-a-project')).toBeVisible();
  await expect(page.locator('body')).toContainText('optpilot');
});
