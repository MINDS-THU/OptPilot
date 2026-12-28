import {expect, test, type Page, type Locator} from '@playwright/test';
import {desktopRelease} from '../src/components/DesktopDownload/release';

async function reachWithTab(page: Page, target: Locator) {
  for (let i = 0; i < 35; i += 1) {
    await page.keyboard.press('Tab');
    if (await target.evaluate(element => element === document.activeElement)) return;
  }
  throw new Error('Primary control was not reachable with Tab');
}

async function openManual(page: Page, link: Locator) {
  const originalUrl = page.url();
  const opened = page.waitForEvent('popup');
  await link.click();
  const manual = await opened;
  await expect(manual).toHaveURL(/\/OptPilot\/reference\/$/);
  await expect(manual.getByRole('heading', {level: 1, name: 'OptPilot Core'})).toBeVisible();
  await expect(page).toHaveURL(originalUrl);
  return manual;
}

for (const locale of [
  {prefix: '', lang: 'en', title: 'Optimize decisions in complex systems',
    desktopGuide: 'Follow the Desktop guide', start: 'Run the full example', download: 'Download Desktop',
    reference: 'Read the definition reference', navigationReference: 'Documentation',
    scope: /optimization tasks with clear interfaces.*Agents.*manage experiments/,
    map: 'Decision tasks in complex systems',
    systems: ['LLM training and inference', 'Agentic AI systems', 'Automated scientific discovery',
      'Power systems', 'Hospital operations', 'Urban rail', 'Supply chains'],
    tasks: [/GPU.*training.*parallelism.*replicas.*Route.*prefill.*decoding/, /processes.*tokens.*compute.*tools.*record.*context window/, /hypotheses.*repeat.*instrument.*conditions/,
      /storage.*generators.*demand/, /beds.*surgery.*discharge/, /interchanges.*crews.*disruptions/, /suppliers.*production.*returns/],
    core: 'Try OptPilot Core',
    walkthrough: 'Watch walkthrough',
    chapters: ['Atlas', 'Library', 'Project graph', 'Compare rules', 'Wait times',
      'New candidate', 'Evaluation', 'Node details', 'Export the project'],
    scenes: 'Example projects', explore: 'View project details', modelHeading: 'Model assumptions and sources',
    sceneNames: ['Wafer Fab', 'Automated Chemistry Lab', 'Three-floor Machining & Assembly Plant'],
    sceneEvidence: [/144 lots/, /weighing boat.*4 mm.*passed a separate simulation check/s, /every five minutes.*30 seconds.*22 lots.*4,407.*5,025/s]},
  {prefix: 'zh-CN/', lang: 'zh-CN', title: '优化复杂系统中的决策',
    desktopGuide: '跟着演示使用 Desktop', start: '运行完整示例', download: '下载桌面客户端',
    reference: '查阅定义规范（英文）', navigationReference: '文档',
    scope: /接口明确的优化任务.*智能体.*管理实验/,
    map: '复杂系统中的决策任务',
    systems: ['大模型训练与推理系统', '智能体系统', '自动科学发现系统', '电力系统', '医院运营', '城市轨道交通', '供应链'],
    tasks: [/训练.*推理.*GPU.*并行.*评测.*副本.*显存.*时延.*预填充.*解码/, /进程.*Token.*算力.*原始信息.*上下文.*工具/, /假设.*复测.*仪器.*交接.*实验条件/,
      /电源.*线路.*机组.*错峰/, /床位.*手术.*急诊.*出院/, /换乘站.*乘务.*检修.*故障/, /供应商.*生产.*补货.*退货/],
    core: '试用 OptPilot Core',
    walkthrough: '观看完整演示',
    chapters: ['环境星图', '项目库', '项目关系图', '比较派车规则', '核对等待时间', '新增候选方案', '登记评测', '查看节点', '打包导出'],
    scenes: '示例项目', explore: '查看项目详情', modelHeading: '模型假设与资料来源',
    sceneNames: ['晶圆厂', '自动化学实验室', '三层机加装配厂'],
    sceneEvidence: [/144 批/, /称量舟.*4 毫米.*通过独立仿真复核/s, /每隔 5 分钟.*30 秒.*22 批.*4,407.*5,025/s]},
]) {
  test(`${locale.lang}: simulation gallery loads and reflows`, async ({page, isMobile}, info) => {
    await page.goto(locale.prefix);
    const gallery = page.getByRole('region', {name: locale.scenes});
    const choices = gallery.locator('li').getByRole('button');
    const images = choices.locator('img');
    const video = gallery.locator('video[controls]');
    const demos = ['wafer-fab', 'automated-lab', 'three-floor-factory'];
    await expect(page.locator('html')).toHaveAttribute('data-has-hydrated', 'true');
    await page.locator('main a[href="#example-projects"]').click();
    await expect(gallery).toBeInViewport();
    await expect(video).toHaveCount(0);
    const covers = await choices.evaluateAll(items => items.map(item => item.getBoundingClientRect().toJSON()));
    expect(covers).toHaveLength(3);
    for (const [a, b] of [[covers[0], covers[1]], [covers[1], covers[2]]]) {
      if (isMobile) {
        expect(b.top).toBeGreaterThan(a.bottom);
      } else {
        expect(b.top).toBeCloseTo(a.top);
        expect(b.left).toBeGreaterThan(a.right);
      }
    }
    if (!isMobile) {
      await page.emulateMedia({reducedMotion: 'reduce'});
      await choices.first().hover();
      await expect(gallery.locator('video')).toHaveCount(0);
      await page.mouse.move(0, 0);
      await page.emulateMedia({reducedMotion: 'no-preference'});
      for (const [index, id] of demos.entries()) {
        const choice = choices.nth(index);
        await choice.hover();
        const preview = choice.locator('video');
        await expect(preview).toHaveAttribute('src', `/OptPilot/${locale.prefix}media/scenes/${id}-preview.mp4`);
        await expect(preview).toHaveJSProperty('muted', true);
        await expect(preview).toHaveAttribute('aria-hidden', 'true');
        if (id === 'three-floor-factory' && await preview.evaluate((el: HTMLVideoElement) =>
          el.canPlayType('video/mp4; codecs="avc1.42E01E"'))) {
          await expect.poll(() => preview.evaluate((el: HTMLVideoElement) =>
            [el.videoWidth, el.videoHeight, el.duration])).toEqual([1152, 720, 4.75]);
        }
      }
      await page.mouse.move(0, 0);
      await expect(gallery.locator('video')).toHaveCount(0);
    }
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
      await expect(video).toBeInViewport();
      await expect(video).toHaveAttribute('preload', 'none');
      await expect(gallery.locator('video')).toHaveCount(1);
      await expect(page).toHaveURL(new RegExp(`demo=${demos[index]}#example-projects$`));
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
    await gallery.getByRole('button', {name: locale.lang === 'en' ? 'All projects' : '返回项目列表'}).click();
    await expect(video).toHaveCount(0);
    await expect(page).not.toHaveURL(/demo=/);
    await expect(choices.last()).toBeFocused();
    await choices.first().press('Enter');
    await expect(video).toBeVisible();
    await video.press('Escape');
    await expect(video).toHaveCount(0);
    await gallery.getByRole('link', {name: new RegExp(locale.explore)}).click();
    await expect(page).toHaveURL(new RegExp(`/OptPilot/${locale.prefix}docs/scenes/?$`));
    await expect(page.getByRole('heading', {level: 1, name: locale.scenes, exact: true})).toBeVisible();
    await expect(page.locator('article #recorded-runs')).toBeVisible();
    if (locale.lang === 'en') await expect(page.locator('article')).not.toContainText(/\p{Script=Han}/u);
    const caseIds = ['wafer-fab', 'automated-lab', 'machining-plant'];
    const overview = page.locator('article p').first();
    const notes = page.locator('article h3[id$="-model"]');
    const sources = page.locator('article p').filter({hasText: locale.lang === 'en' ? /^Sources\./ : /^资料来源/});
    await expect(notes).toHaveCount(caseIds.length);
    await expect(sources).toHaveCount(caseIds.length);
    for (const [index, filename] of filenames.entries()) {
      await expect(overview.locator(`a[href="#${caseIds[index]}"]`)).toBeVisible();
      await expect(notes.nth(index)).toContainText(locale.modelHeading);
      if (caseIds[index] === 'machining-plant') {
        await expect(sources.nth(index)).toContainText(locale.lang === 'en'
          ? /OptPilot team.*synthetic factory/ : /OptPilot 团队.*合成案例/);
        await expect(page.locator('article')).not.toContainText(/三维素材|3D assets|MuJoCo Menagerie|Kenney Factory Kit/);
      } else {
        await expect(sources.nth(index).locator('a[href^="https://"]').first()).toBeVisible();
      }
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
    await expect(video).toHaveJSProperty('paused', true);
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

  test(`${locale.lang}: scope is visible before the project gallery`, async ({page, isMobile}, info) => {
    await page.emulateMedia({reducedMotion: 'reduce'});
    // Simulate missing static system images. The four drawings travel with
    // the homepage and the fifteen technical illustrations use bundled URLs.
    await page.route('**/media/systems/**', route => route.abort());
    await page.goto(locale.prefix);
    await expect(page.locator('html')).toHaveAttribute('lang', locale.lang);
    const hero = page.getByRole('region', {name: locale.title});
    await expect(hero.getByRole('heading', {level: 1, name: locale.title})).toBeVisible();
    await expect(page.locator('html')).toHaveAttribute('data-has-hydrated', 'true');
    if (locale.lang === 'en') await expect(hero).toContainText(`From ${locale.systems[1]} to power grids`);
    const initialURL = page.url();
    const diagram = hero.getByRole('figure', {name: locale.map});
    const examples = diagram.getByRole('listitem');
    await expect(examples).toHaveCount(locale.systems.length);
    for (const [index, name] of locale.systems.entries()) {
      await expect(examples.nth(index).locator('strong')).toHaveText(name);
      await expect(examples.nth(index).locator('p')).toHaveText(locale.tasks[index]);
      if (index < 3) continue;
      const image = examples.nth(index).locator('img');
      expect(await image.evaluate((img: HTMLImageElement) => img.src.startsWith('data:image/webp;'))).toBe(true);
      await image.evaluate((img: HTMLImageElement) => img.decode());
      expect(await image.evaluate((img: HTMLImageElement) => img.naturalWidth)).toBeGreaterThan(0);
    }
    // Each industry illustration pairs a responsive wash with the original drawing.
    for (const scene of await diagram.locator('li:has(img)').all()) {
      const art = await scene.locator('img').boundingBox();
      const wash = await scene.locator('svg[aria-hidden="true"]').boundingBox();
      expect(art).not.toBeNull();
      expect(wash).toEqual(art);
    }
    await expect(diagram.locator('button, a, dialog, [tabindex], [aria-haspopup]')).toHaveCount(0);
    const diagramLabels = locale.lang === 'en'
      ? [/Distributed training.*Online inference.*Data and model parallelism.*Routing and batching.*Model replicas/, /Agent processes.*LLM context windows.*Full system record/,
        /Scientific decisions.*Workflow design.*Parallel scheduling.*Execution and control/]
      : [/分布式训练.*在线推理.*数据并行与模型并行.*请求路由与连续批处理.*模型副本/, /智能体进程.*LLM 上下文窗口.*系统全量原始信息/,
        /科学决策.*实验编排.*并行调度.*执行与控制/];
    for (const [index, names] of diagramLabels.entries()) {
      const drawing = examples.nth(index);
      const svg = drawing.locator('svg[role="img"]');
      await expect(svg).toHaveAttribute('aria-label', /.+/);
      await expect(svg).toContainText(names);
      const sketches = svg.locator('image');
      await expect(sketches).toHaveCount([5, 6, 4][index]);
      const sizes = await sketches.evaluateAll(nodes => Promise.all(nodes.map(async node => {
        const img = new Image();
        img.src = node.getAttribute('href')!;
        await img.decode();
        return img.naturalWidth;
      })));
      expect(sizes.every(width => width > 0)).toBe(true);
      const labels = drawing.locator('svg text');
      expect(await labels.count()).toBeGreaterThanOrEqual(3);
      expect(await labels.evaluateAll(nodes => nodes.every(node => {
        const box = node.getBoundingClientRect();
        const image = node.closest('svg')!.getBoundingClientRect();
        return box.left >= image.left && box.right <= image.right && box.top >= image.top && box.bottom <= image.bottom;
      }))).toBe(true);
      await expect(svg).not.toHaveCSS('cursor', /pointer|zoom-in/);
      await svg.click();
      await expect(page.getByRole('dialog')).toHaveCount(0);
      await expect(page).toHaveURL(initialURL);
    }
    const sections = await page.locator('main > section[id]').evaluateAll(nodes => nodes.map(node => node.id));
    expect(sections).toEqual(['example-projects', 'core', 'desktop']);
    await expect(hero.getByText(locale.scope)).toBeVisible();
    const actions = hero.getByRole('link');
    await expect(actions).toHaveCount(4);
    await expect(actions.locator('svg[aria-hidden=true]')).toHaveCount(4);
    const boxes = await actions.evaluateAll(links => links.map(link => link.getBoundingClientRect().toJSON()));
    expect(new Set(boxes.map(box => box.top)).size).toBe(isMobile ? 2 : 1);
    for (const box of boxes) {
      expect(Math.abs(box.width - boxes[0].width)).toBeLessThan(1);
      expect(box.height).toBe(boxes[0].height);
      expect(box.height).toBeGreaterThanOrEqual(44);
    }
    if (locale.lang === 'en') await expect(page.locator('main')).not.toContainText(/\p{Script=Han}/u);
    await expect(page.locator('main')).not.toContainText(/BM25|which dispatch rule handles the same shift|同样一个班次/i);
    await page.evaluate(() => window.scrollTo({top: 0, behavior: 'instant'}));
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

  test(`${locale.lang}: seven fab tasks share four operations before the worked example`, async ({page}) => {
    await page.goto(locale.prefix + '#core');
    await expect(page.locator('html')).toHaveAttribute('data-has-hydrated', 'true');
    const chart = page.locator('#fab-tasks');
    const detail = chart.locator('#fab-task-detail');
    const choice = chart.locator('button[aria-pressed=true]');
    await expect(choice).toHaveAttribute('data-task', 'capacity');
    await expect(detail.locator('code')).toHaveText(['assign_oht', 'select_stocker']);
    await expect(chart.locator('svg')).toHaveCount(4);
    const operations = {
      dispatch: ['dispatch'], traffic: ['assign_oht'], stocker: ['select_stocker'],
      furnace: ['pair_furnace'], rush: ['dispatch', 'assign_oht'],
      joint: ['dispatch', 'assign_oht', 'select_stocker', 'pair_furnace'],
      capacity: ['assign_oht', 'select_stocker'],
    };
    await expect(chart.getByRole('button')).toHaveCount(Object.keys(operations).length);
    for (const [key, controls] of Object.entries(operations)) {
      const row = chart.locator(`button[data-task="${key}"]`);
      if (key === 'capacity') await row.press('Enter');
      else await row.click();
      await expect(choice).toHaveAttribute('data-task', key);
      await expect(choice).toHaveAttribute('aria-controls', 'fab-task-detail');
      await expect(detail.locator('code')).toHaveText(controls);
      expect(await row.locator('[data-controlled=true]').evaluateAll(nodes =>
        nodes.map(node => node.getAttribute('data-operation')))).toEqual(controls);
      await expect(row.locator('[data-join=true]')).toHaveCount(controls.length - 1);
      expect(await row.evaluate(el => el.getBoundingClientRect().height)).toBeGreaterThanOrEqual(44);
    }
    const example = page.locator('#fab-example');
    expect((await chart.boundingBox())!.y).toBeLessThan((await example.boundingBox())!.y);
    await expect(page.locator('#fab-example + p')).toContainText('360');
    const caption = chart.locator('figcaption');
    await expect(caption).toContainText(locale.lang === 'en' ? 'synthetic data' : '合成数据');
    await caption.locator('a').click();
    await expect(page.locator('#fab-model')).toBeInViewport();
    await expect(page.locator('article')).toContainText('FACTORY-SOURCES.md');
    await expect(page.locator('article')).toContainText('data.json');
  });

  test(`${locale.lang}: Core graph connects the six definitions to their Python code`, async ({page}) => {
    await page.goto(locale.prefix);
    await expect(page.locator('html')).toHaveAttribute('data-has-hydrated', 'true');
    const entry = page.getByRole('link', {name: locale.core});
    await reachWithTab(page, entry);
    await page.keyboard.press('Enter');
    await expect(page).toHaveURL(/#core$/);
    const core = page.locator('#core');
    await expect(core.locator('h2')).toContainText(locale.lang === 'en' ? 'optimization problems' : '复杂系统');
    await expect(core.locator('h2')).not.toContainText(/wafer fab|晶圆厂/i);
    await expect(core.locator('h2 + p')).toContainText(locale.lang === 'en'
      ? /levels.*interfaces.*agents.*manage experiments/
      : /决策层级.*环节.*接口.*智能体.*管理实验/);
    await expect(core.locator('#fab-title')).toContainText(locale.lang === 'en' ? 'Wafer fab' : '晶圆厂');
    await expect(core.locator('table')).toHaveCount(0);
    await expect(core).not.toContainText(/55 minutes|55 分钟|31:59:14|本地试算结果/);
    await expect(core.locator('#fab-example h3')).toContainText(locale.lang === 'en' ? 'maintenance' : '检修');
    const graph = core.getByRole('group');
    await expect(graph.getByRole('button')).toHaveCount(6);
    await expect(graph.locator('small')).toHaveText(['×2', '×2']);
    const paths = graph.locator('svg:visible > path[data-from]');
    const edges = [
      'EnvironmentInterface-Environment', 'EnvironmentInterface-Task',
      'Task-TaskInstance', 'Task-Candidate', 'Environment-Evaluation',
      'TaskInstance-Evaluation', 'Candidate-Evaluation',
    ];
    expect(await paths.evaluateAll(items => items.map(path =>
      path.getAttribute('data-from') + '-' + path.getAttribute('data-to')))).toEqual(edges);
    const selected = graph.locator('button[aria-pressed=true]');
    await expect(selected).toHaveAttribute('data-kind', 'EnvironmentInterface');
    await expect(core.locator('a[href$="#run-a-comparison-with-core"]')).toHaveCount(1);
    await expect(core).not.toContainText(/uv run|\$FAB|v-[a-f0-9]{8}…/);
    await expect(core.locator('samp')).toHaveCount(0);
    const steps = [
      ['EnvironmentInterface', ['from optpilot import simcraft', 'simcraft.load_project(', 'import register_definition, read_definition', 'read_definition(store, ref)', 'simcraft.describe(model)', 'demo-store', '["operations"]', '["events"]',
        '["assign_oht"]', '["call_mode"]', '["arguments_schema"]["required"]']],
      ['Environment', ['"environment_interface": interface', 'provider.py']],
      ['Task', ['"assign_oht"', '"select_stocker"', '"/shift_completed": "maximize"', '"/last_s": "minimize"']],
      ['TaskInstance', ['"task": task', '"fleet": 20', '48 * 3600', '360', '7482']],
      ['Candidate', ['"oldest"', '"nearest"', 'controller.py', '"task": task']],
      ['Evaluation', ['"simulation": environment', '"instances": [instance]', '"controller": candidate', 'procedure.py']],
    ] as const;
    const panel = core.locator('#core-definition');
    for (const [kind, fields] of steps) {
      const button = graph.locator('#select-' + kind);
      await button.click();
      await expect(button).toHaveAttribute('aria-controls', 'core-definition');
      await expect(selected).toHaveCount(1);
      await expect(selected).toHaveAttribute('data-kind', kind);
      await expect(panel).toHaveAttribute('aria-labelledby', 'select-' + kind);
      await expect(panel.locator('h3')).toBeInViewport();
      await expect(paths.and(graph.locator('[data-active=true]'))).toHaveCount(
        edges.filter(edge => edge.split('-').includes(kind)).length);
      const snippet = panel.locator('#code-' + kind + ' pre');
      await expect(snippet).toBeVisible();
      expect(await snippet.evaluate(pre => pre.scrollWidth <= pre.clientWidth + 1)).toBe(true);
      await expect(snippet).toContainText('from optpilot.definition_store import register_definition');
      if (kind !== 'EnvironmentInterface') {
        await expect(snippet).toContainText('from catalog.wafer_fab.define import');
      }
      await expect(panel.getByText(/^(Runnable example|Python excerpt|可运行示例|Python 代码节选)$/)).toBeVisible();
      for (const field of ['register_definition(', '["ref"]', ...fields]) {
        await expect(snippet).toContainText(field);
      }
      // Each object explains its general role before introducing the fab.
      const purpose = panel.locator('h3 ~ p');
      const example = panel.locator('h4 + dl');
      await expect(purpose).toHaveCount(2);
      for (const paragraph of await purpose.all()) {
        await expect(paragraph).not.toContainText(/晶圆厂|天车|派车|车号|wafer fab|vehicle|assign_oht|L0058/i);
      }
      await expect(panel.locator('p + h4')).toHaveText(locale.lang === 'en' ? 'In the wafer fab' : '晶圆厂示例');
      await expect(example).toBeVisible();
      if (kind === 'EnvironmentInterface') {
        await expect(purpose.last()).toContainText(locale.lang === 'en'
          ? /parameters.*source code.*submit.*request.*both/
          : /参数.*源代码.*主动提交.*请求.*两种方式/);
        await expect(example).toContainText(/assign_oht.*choice.*3,681.*3,662.*19/);
        await expect(example).toContainText(locale.lang === 'en' ? 'shared tracks' : '占用轨道');
        await expect(panel.locator('#code-EnvironmentInterface p')).toContainText(/on_request.*choice.*finished/);
      }
      if (kind === 'Environment') {
        await expect(purpose.last()).toContainText(locale.lang === 'en'
          ? /software project.*simulation model.*client.*live system/
          : /软件项目.*仿真模型.*真实系统.*客户端/);
        await expect(example).toContainText(locale.lang === 'en' ? 'track segments' : '预约轨道');
        await expect(panel.locator('#code-Environment p')).toContainText(/provider_source.*provider\.py/);
      }
      if (kind === 'Task') {
        await expect(purpose.first()).toContainText(locale.lang === 'en' ? /observe.*constraints.*score/ : /信息.*约束.*评价/);
        await expect(example).toContainText(/assign_oht.*select_stocker/);
      }
      if (kind === 'TaskInstance') {
        await expect(example).toContainText(/20.*360.*144.*216.*48.*23.*7,482/);
      }
      if (kind === 'Evaluation') {
        await expect(purpose.first()).toContainText(locale.lang === 'en' ? 'experiment plan' : '实验计划');
        await expect(example).toContainText(locale.lang === 'en' ? 'third rule' : '第三种规则');
      }
      if (kind === 'Candidate') {
        for (const id of ['V08', 'V09', 'L0058']) await expect(example).toContainText(id);
      }
    }
    await graph.locator('#select-Task').press('Space');
    await expect(selected).toHaveAttribute('data-kind', 'Task');
    // The graph handles navigation. The example panel stays focused on the code.
    await expect(panel.locator('button[aria-controls="core-definition"], a')).toHaveCount(0);
    const summary = core.locator('[data-core-source] summary');
    await summary.click();
    const script = core.locator('[data-core-source] pre');
    await expect(script).toBeVisible();
    await expect(script).toContainText('def define(project, store)');
    await expect(script).toContainText('if actual != expected:');
    await summary.click();
    await expect(core.locator('a[href="/OptPilot/reference/definition-contracts/"]')).toHaveCount(0);
    await page.locator('html').evaluate(html => html.setAttribute('data-theme', 'dark'));
    await graph.locator('#select-Evaluation').click();
    await expect(panel.locator('#code-Evaluation')).toBeVisible();
    expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(await page.evaluate(() => window.innerWidth + 1));
  });

  test(`${locale.lang}: the atlas cover previews silently and starts the full recording`, async ({page, isMobile}) => {
    await page.goto(locale.prefix + '#walkthrough');
    await expect(page.locator('html')).toHaveAttribute('data-has-hydrated', 'true');
    const demo = page.locator('#walkthrough');
    const player = demo.locator('video[poster]');
    const cover = demo.getByRole('button', {name: locale.lang === 'en' ? /Play.*Wafer Fab/ : /播放晶圆厂实录/});
    const preview = cover.locator('video');
    const media = `/OptPilot/${locale.prefix}media/demos/${locale.lang}/walkthrough`;
    await expect(player).toHaveJSProperty('controls', false);
    await expect(cover).toHaveText('3:00');
    await expect(cover.locator('img')).toHaveAttribute('src', media + '.jpg');
    await expect(cover.locator('img')).toHaveCSS('filter', 'none');
    await expect(cover.locator('img')).toHaveCSS('opacity', '1');
    await expect(player).toHaveCSS('opacity', '0');
    // Read both bounds in one frame, even during the initial scroll to #walkthrough.
    const offsets = await cover.getByText('3:00').evaluate(badge => {
      const bounds = badge.closest('button')!.getBoundingClientRect();
      const rect = badge.getBoundingClientRect();
      return [rect.left - bounds.left, bounds.bottom - rect.bottom];
    });
    for (const offset of offsets) {
      expect(offset).toBeGreaterThan(0);
      expect(offset).toBeLessThan(32);
    }
    const playable = await player.evaluate((el: HTMLVideoElement) => el.canPlayType('video/mp4; codecs="avc1.42E01E"'));
    if (!isMobile) {
      await page.emulateMedia({reducedMotion: 'reduce'});
      await cover.hover();
      await expect(preview).toHaveCount(0);
      await page.mouse.move(0, 0);
      await page.emulateMedia({reducedMotion: 'no-preference'});
      await cover.hover();
      await expect(preview).toHaveAttribute('src', media + '-preview.mp4');
      await expect(preview).toHaveJSProperty('muted', true);
      if (playable) await expect(preview).toHaveJSProperty('duration', 4.75);
      await page.mouse.move(0, 0);
      await expect(preview).toHaveCount(0);
    }
    await expect(player).toHaveJSProperty('currentTime', 0);
    await expect(player).toHaveJSProperty('paused', true);
    if (!playable) return;
    await player.evaluate((el: HTMLVideoElement) => {el.muted = true;});
    if (isMobile) await cover.tap();
    else await cover.press('Enter');
    await expect(cover).toHaveCount(0);
    await expect(player).toHaveJSProperty('controls', true);
    await expect(player).toHaveJSProperty('paused', false);
    await player.evaluate((el: HTMLVideoElement) => el.pause());
    await expect(player).toHaveJSProperty('controls', true);
  });

  test(`${locale.lang}: opens the full walkthrough in the site language`, async ({page}) => {
    await page.goto(locale.prefix);
    await page.getByRole('link', {name: locale.walkthrough}).click();
    await expect(page).toHaveURL(/#walkthrough$/);
    const desktop = page.locator('#desktop');
    const walkthrough = desktop.locator('#walkthrough');
    const video = walkthrough.locator('video[poster]');
    await expect(video).toBeInViewport();
    const capabilities = locale.lang === 'en'
      ? ['project graph', 'test the interface', 'candidate generator', 'tools and permissions']
      : ['关系图', '测试接口', '方案生成器', '授权的工具'];
    for (const term of ['OptPilot Core', 'Codex', 'Claude Code', 'Gemini CLI', 'OpenCode', 'DeepSeek Harness', 'ACP', ...capabilities]) {
      await expect(desktop).toContainText(term);
    }
    const intro = desktop.locator('p').filter({hasText: 'OptPilot Core'});
    // Agents can help frame the problem. Only the recorded example starts with an existing task.
    await expect(intro).toContainText(locale.lang === 'en'
      ? /agent can .*help you.*optimization tasks.*environment interface.*evaluate solutions/
      : /智能体.*一起.*优化任务.*环境接口.*评测标准/);
    await expect(intro).toContainText(locale.lang === 'en'
      ? 'Desktop includes OptPilot Core' : 'Desktop 内置的 OptPilot Core');
    await expect(walkthrough.locator('p')).toContainText(locale.lang === 'en'
      ? /existing Wafer Fab task.*two dispatch rules/ : /已有.*任务.*两种派车规则/);
    const ccSwitch = desktop.getByRole('link', {name: 'CC Switch'});
    await expect(ccSwitch).toHaveAttribute('href', 'https://github.com/farion1231/cc-switch');
    const usage = desktop.locator('p').filter({hasText: 'CC Switch'});
    const features = locale.lang === 'en'
      ? ['built-in', 'model providers', 'estimated costs']
      : ['内置', '模型服务商', '预估费用'];
    for (const term of ['macOS', 'Windows', 'Linux', ...features]) {
      await expect(usage).toContainText(term);
    }
    await expect(walkthrough).toContainText(locale.lang === 'en' ? 'Wafer Fab' : '晶圆厂');
    await expect(walkthrough.locator('figcaption')).toHaveCount(0);
    await expect(walkthrough.locator('time[datetime="PT3M"]')).toHaveText('03:00');
    await expect(walkthrough.locator('p')).toContainText(locale.lang === 'en'
      ? /evaluation node.*candidate.*code/ : /评测节点.*候选方案.*代码/);
    const asset = `/OptPilot/${locale.prefix}media/demos/${locale.lang}/walkthrough`;
    await expect(video).toHaveAttribute('src', asset + '.mp4');
    await expect(video).toHaveAttribute('poster', asset + '.jpg');
    await expect(video).toHaveAttribute('preload', 'metadata');
    await expect(video.locator('track')).toHaveAttribute('src', asset + '.vtt');
    await expect(video.locator('track')).toHaveAttribute('srclang', locale.lang);
    const captions = await page.request.get(asset + '.vtt');
    const transcript = await captions.text();
    expect(transcript).toMatch(/^WEBVTT/);
    for (const term of ['Codex', '20', '95', '55', '28', 'policies.py', '00:03:00.000']) expect(transcript).toContain(term);
    await video.evaluate(async el => {
      const poster = new Image();
      poster.src = (el as HTMLVideoElement).poster;
      await poster.decode();
    });

    const dialogue = desktop.locator('details');
    await dialogue.locator('summary').click();
    await expect(dialogue.locator('dl')).toHaveCount(5);
    const full = await page.request.get(await dialogue.locator('a[download]').getAttribute('href') as string);
    const conversation = await full.text();
    expect(conversation.match(/^### Codex$/gm)).toHaveLength(5);
    for (const question of await dialogue.locator('dl dd:first-of-type').allTextContents()) {
      expect(conversation).toContain(question);
    }
    for (const term of ['20', '95', '55', '28', 'comparison.json']) await expect(dialogue).toContainText(term);
    const trial = await page.request.get(await dialogue.locator('a[href$="comparison.json"]').getAttribute('href') as string);
    const report = await trial.json();
    expect(report.formal_evaluation).toBe(false);
    expect(report.task.id).toBe('wafer-fab-capacity-task');
    expect(report.runs).toHaveLength(2);
    expect(report.runs[0].instance).toBe(report.runs[1].instance);
    const [idle, arrival] = report.runs;
    expect([idle.policy, arrival.policy]).toEqual(['oldest', 'nearest']);
    expect(Math.round(idle.score.last_s - arrival.score.last_s)).toBe(3292);
    expect(Math.round(idle.metrics.queue_s - arrival.metrics.queue_s)).toBe(1691);
    const newTrial = dialogue.locator('a[href$="five-second.json"]');
    await expect(newTrial).toHaveAttribute('href', `/OptPilot/${locale.prefix}media/demos/${locale.lang}/five-second.json`);
    const followUp = await page.request.get(await newTrial.getAttribute('href') as string);
    const third = await followUp.json();
    expect(third.formal_evaluation).toBe(false);
    expect(third.task.ref).toBe(report.task.ref);
    expect(third.runs).toHaveLength(1);
    const added = third.runs[0];
    expect(added.instance).toBe(idle.instance);
    expect(added.environment).toBe(idle.environment);
    expect(added.initial).toEqual(arrival.initial);
    expect(added.score.shift_completed).toBe(arrival.score.shift_completed);
    expect(added.score.completed).toBe(360);
    expect(Math.round(added.score.last_s - arrival.score.last_s)).toBe(145);
    for (const kind of ['candidate', 'evaluation']) {
      expect(added[kind].ref).toBeTruthy();
      expect([idle[kind].ref, arrival[kind].ref]).not.toContain(added[kind].ref);
    }
    expect(report.runs.map((run: typeof idle) => Math.round(run.score.last_s))).toEqual([115154, 111862]);
    for (const run of report.runs) {
      expect(run.initial.fleet).toBe(20);
      expect(run.score.shift_completed).toBe(95);
      expect(run.score.completed).toBe(360);
    }
    await dialogue.locator('summary').click();
    const chapters = walkthrough.getByRole('listitem').getByRole('button');
    const starts = [0, 11, 23, 45, 66, 80, 103, 132, 156];
    await expect(chapters).toHaveCount(starts.length);
    await expect(chapters).toContainText(locale.chapters);
    await expect(walkthrough.locator('ol button span')).toHaveText(['0:00', '0:11', '0:23', '0:45', '1:06', '1:20', '1:43', '2:12', '2:36']);
    const timeline = walkthrough.locator('ol');
    const tops = await chapters.evaluateAll(buttons => buttons.map(button => button.getBoundingClientRect().top));
    expect(new Set(tops).size).toBe(1);
    if (page.viewportSize()!.width >= 1200) {
      expect(await timeline.evaluate(list => list.scrollWidth <= list.clientWidth)).toBe(true);
    } else if (page.viewportSize()!.width < 800) {
      expect(await timeline.evaluate(list => list.scrollWidth > list.clientWidth)).toBe(true);
    }
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth + 1)).toBe(true);
    expect(await chapters.evaluateAll(buttons => buttons.every(button =>
      button.scrollWidth <= button.clientWidth + 1 && button.clientHeight >= 44))).toBe(true);
    if (await video.evaluate((player: HTMLVideoElement) => player.canPlayType('video/mp4; codecs="avc1.42E01E"'))) {
      await video.evaluate((player: HTMLVideoElement) => {
        player.muted = true;
        player.currentTime = 0.01;
      });
      await expect.poll(() => video.evaluate((player: HTMLVideoElement) =>
        !player.seeking && player.readyState >= HTMLMediaElement.HAVE_CURRENT_DATA)).toBe(true);
      // The poster should show the opening atlas. Allow for JPEG and video compression.
      const difference = await video.evaluate(async (player: HTMLVideoElement) => {
        const poster = new Image();
        poster.src = player.poster;
        await poster.decode();
        const canvas = document.createElement('canvas');
        canvas.width = 160;
        canvas.height = 90;
        const ctx = canvas.getContext('2d')!;
        const sample = (source: CanvasImageSource) => {
          ctx.drawImage(source, 0, 0, canvas.width, canvas.height);
          return ctx.getImageData(0, 0, canvas.width, canvas.height).data;
        };
        const first = sample(player);
        return sample(poster).reduce((sum, v, i) => sum + Math.abs(v - first[i]), 0) / first.length;
      });
      expect(difference).toBeLessThan(5);
      await expect(video).toHaveJSProperty('controls', false);
      for (const index of [7, 2, 4, 1, 5, 8, 6, 3, 0]) {
        await chapters.nth(index).click();
        await expect(video).toHaveJSProperty('controls', true);
        await expect(walkthrough.locator('button img')).toHaveCount(0);
        await expect(chapters.nth(index)).toHaveAttribute('aria-current', 'step');
        await expect.poll(() => video.evaluate((player: HTMLVideoElement) => player.currentTime)).toBeGreaterThan(starts[index]);
        await video.evaluate((player: HTMLVideoElement) => player.pause());
      }
      expect(await video.evaluate((player: HTMLVideoElement) => player.duration)).toBeCloseTo(180, 0);
      // Seeking in the video should reveal an offscreen chapter without scrolling the page.
      await video.evaluate((player: HTMLVideoElement) => {player.currentTime = 158;});
      await expect(chapters.last()).toHaveAttribute('aria-current', 'step');
      await expect.poll(() => timeline.evaluate(list => list.scrollWidth - list.scrollLeft - list.clientWidth))
        .toBeLessThanOrEqual(1);
    }
  });

  test(`${locale.lang}: navigation and manual use the same active colors`, async ({page, isMobile}) => {
    // Exercise the first width above the mobile breakpoint with the full set of links.
    if (!isMobile) await page.setViewportSize({width: 997, height: 820});
    await page.goto(`${locale.prefix}docs/start/`);
    await expect(page.locator('html')).toHaveAttribute('data-has-hydrated', 'true');
    const link = page.locator('article section:visible p a').first();
    const accent = await link.evaluate(el => getComputedStyle(el).color);
    await expect(link).toHaveCSS('text-decoration-line', 'underline');
    if (isMobile) await page.locator('.navbar__toggle').click();
    const menu = page.locator(isMobile ? '.navbar-sidebar' : '.navbar__inner');
    const active = menu.locator(isMobile ? '.menu__link--active' : '.navbar__link--active');
    await expect(active).toHaveText(locale.lang === 'en' ? 'Getting Started' : '快速上手');
    const productLinks = menu.locator(isMobile ? 'a.menu__link' : 'a.navbar__link');
    const manual = productLinks.nth(-2);
    const github = menu.locator('a[href="https://github.com/MINDS-THU/OptPilot"]');
    await expect(productLinks.last()).toHaveRole('button');
    await expect(manual).toHaveAttribute('href', '/OptPilot/reference/');
    await expect(manual).toHaveText(locale.navigationReference);
    await expect(manual).toHaveAttribute('target', '_blank');
    await expect(github).toHaveAttribute('target', '_blank');
    const arrow = (link: Locator) => link.evaluate(element => {
      const icon = getComputedStyle(element, '::after');
      return {content: icon.content, color: icon.color, size: icon.fontSize, gap: icon.marginLeft};
    });
    const githubArrow = await arrow(github);
    expect(githubArrow.content).toContain('↗');
    expect(await arrow(manual)).toEqual(githubArrow);
    for (const link of [github, manual]) {
      await expect(link.locator('svg')).toHaveCSS('clip-path', 'inset(50%)');
    }
    await expect(productLinks.nth(1)).toHaveAttribute('href', new RegExp(locale.prefix + 'docs/scenes/?$'));
    await expect(menu.locator('a[href$="/docs/ecosystem"], a[href$="/docs/ecosystem/"]')).toHaveCount(1);
    await expect(active).toHaveCSS('color', accent);
    await expect(active).toHaveCSS('font-size', '16px');
    const selection = await active.evaluate(el => getComputedStyle(el).backgroundColor);
    expect(selection).not.toBe('rgba(0, 0, 0, 0)');
    if (!isMobile) {
      const items = menu.locator('.navbar__brand, .navbar__link');
      expect(await items.evaluateAll(nodes => {
        const boxes = nodes.map(el => el.getBoundingClientRect());
        return boxes.every((box, i) => box.right <= innerWidth && (!i || box.left >= boxes[i - 1].right));
      })).toBe(true);
    }
    const docs = await openManual(page, manual);
    await expect(docs.locator('.md-content p a').first()).toHaveCSS('color', accent);
    await expect(docs.locator('link[href^="https://fonts.googleapis.com/"]')).toHaveCount(0);
    await expect(docs.locator('.md-nav--primary .md-nav__link--active').first()).toHaveCSS('background-color', selection);
  });

  test(`${locale.lang}: download links match the release and verification commands`, async ({page, isMobile}) => {
    const base = `${locale.prefix}docs/demo/`;
    await page.goto(base);
    await expect(page.locator('html')).toHaveAttribute('data-has-hydrated', 'true');
    const article = page.locator('article');
    const {version, date, bytes, storeId, macSigning} = desktopRelease;
    expect(version).toBe('0.3.5');
    expect(date).toMatch(/^\d{4}-\d{2}-\d{2}$/);
    expect(macSigning).toBe('notarized');
    expect(storeId).toBeNull();
    for (const size of Object.values(bytes)) expect(size).toBeGreaterThan(0);
    if (date) {
      await expect(article.locator('time')).toHaveAttribute('datetime', date);
    } else {
      await expect(article.locator('time')).toHaveCount(0);
    }
    await expect(article.locator(`a[href$="/releases/tag/v${version}"]`).first()).toBeVisible();
    const windows = article.getByRole('region', {name: 'Windows', exact: true});
    await expect(windows.locator('a[download$=".exe"]')).toContainText(/unsigned|未签名/i);
    const store = article.locator('a[href^="https://apps.microsoft.com/"]');
    if (storeId) {
      await expect(store).toHaveAttribute('href', `https://apps.microsoft.com/detail/${storeId}`);
      await expect(store).toBeVisible();
    } else {
      await expect(store).toHaveCount(0);
      await expect(windows).toContainText(/Microsoft Store.*(?:Not yet listed|暂未上架)/);
    }
    const install = article.locator('#installation');
    await expect(install).toContainText(/unknown publisher|未知发布者/i);
    await expect(install).toContainText('SHA-256');
    for (const term of ['glibc 2.39', 'FUSE', 'unshare -Ur true', 'Chromium']) await expect(install).toContainText(term);
    await expect(install).toContainText(macSigning === 'notarized'
      ? /notarized by Apple|通过 Apple 公证/
      : macSigning === 'developer-id' ? /Notarization is unconfirmed|尚未确认公证状态/ : /not notarized|未经 Apple 公证/);
    const release = `https://github.com/MINDS-THU/OptPilot/releases/download/v${version}/`;
    const packages = [
      ['macOS-arm64.dmg', bytes.mac], ['Windows-x64.exe', bytes.win],
      ['Linux-x64.AppImage', bytes.linux], ['Linux-x64.deb', bytes.deb],
    ] as const;
    const downloads = article.locator('a[download]');
    await expect(downloads).toHaveCount(packages.length + 2);
    await expect(article.getByText('SHA256SUMS.txt', {exact: false}).first()).toHaveAttribute('href', release + 'SHA256SUMS.txt');
    await article.locator('a[href="#license"]').click();
    const license = article.locator('#license');
    const terms = license.locator('a[download="LICENSE-DESKTOP.txt"]');
    await expect(terms).toBeVisible();
    await expect(terms).toHaveAttribute('href', release + 'LICENSE-DESKTOP.txt');
    await expect(license).toContainText(/proprietary license|专有许可/);
    await expect(license).toContainText(/commercial work|商业项目/);
    await expect(license.locator('a[href$="/OptPilot/blob/main/LICENSE"]')).toContainText('Apache 2.0');
    const verify = article.locator('#verify');
    await expect(verify.locator('pre').first()).toBeHidden();
    await article.locator('a[href="#verify"]').click();
    await expect(verify.locator('summary')).toBeInViewport();
    for (const [suffix, size] of packages) {
      const file = `OptPilot-${version}-${suffix}`;
      const link = article.locator(`a[download="${file}"]`);
      await expect(link).toBeVisible();
      await expect(link).toHaveAttribute('href', release + file);
      if (size !== null) {
        await expect(link).toContainText(`${Math.round(size / 1e6)} MB`);
      } else {
        await expect(link).not.toContainText('MB');
      }
      await expect(verify.locator('pre').filter({hasText: file})).toBeVisible();
    }
    await verify.locator('summary').press('Space');
    await expect(verify.locator('pre').first()).toBeHidden();
    await article.locator('a[href="#verify"]').click();
    await expect(verify.locator('pre').first()).toBeVisible();
    await article.locator('a[href="#projects"]').click();
    await expect(article.locator('#projects p').first()).toBeVisible();
    const projects = article.locator('#projects');
    await expect(projects).toContainText('Desktop 0.3.0');
    await expect(article).not.toContainText('Desktop 0.2.0');
    await expect(projects.locator('a[href="https://github.com/MINDS-THU/OptPilot/releases/tag/examples-v0.3.0"]')).toBeVisible();
    await page.goto(base + '#agent-setup');
    const agent = article.locator('#agent-setup');
    await expect(agent.locator('summary')).toBeInViewport();
    await expect(agent.locator('p').first()).toBeVisible();
    await expect(agent.locator('summary')).toContainText(`Desktop ${version}`);
    await expect(agent).toContainText('Agent Client Protocol');
    for (const name of ['Codex', 'Claude Code', 'Gemini CLI', 'OpenCode', 'DeepSeek Harness']) {
      await expect(agent.locator('p').first()).toContainText(name);
    }
    await expect(agent).toContainText('Volta');
    await expect(agent).toContainText('Could not determine LocalAppData directory');
    const providerActions = locale.lang === 'en'
      ? ['Configure provider', 'Save only', 'Save and apply', 'Restore local settings']
      : ['配置供应商', '仅保存', '保存并应用', '恢复本机配置'];
    for (const action of providerActions) await expect(agent).toContainText(action);
    const discoveryActions = locale.lang === 'en'
      ? ['Add agent', 'On this computer', 'Rescan', 'Found · Connect', 'Check and connect']
      : ['添加智能体', '从本机添加', '重新扫描', '已发现，待连接', '检查并连接'];
    for (const label of [...discoveryActions, '401']) await expect(agent).toContainText(label);
    for (const term of ['CC Switch', 'macOS', 'Windows', 'Linux', 'MCP', locale.lang === 'en' ? 'sync local usage' : '同步本机用量']) {
      await expect(agent).toContainText(term);
    }
    await page.setViewportSize({width: isMobile ? 320 : 980, height: 800});
    expect(await downloads.evaluateAll(links => links.every(el =>
      el.scrollWidth <= el.clientWidth + 1 && el.getBoundingClientRect().right <= innerWidth))).toBe(true);
  });

  test(`${locale.lang}: product routes and technical reference stay reachable`, async ({page, isMobile}) => {
    const errors: string[] = [];
    page.on('pageerror', error => errors.push(error.message));
    await page.goto(locale.prefix);
    await expect(page.locator('html')).toHaveAttribute('data-has-hydrated', 'true');
    const main = page.getByRole('main');
    const guide = main.getByRole('link', {name: locale.desktopGuide});
    await guide.click();
    await expect(page).toHaveURL(new RegExp(`/OptPilot/${locale.prefix}docs/start/?#desktop$`));
    await expect(page.locator('article #desktop-install')).toBeVisible();
    await expect(page.locator('article #install-core')).toBeHidden();
    await page.reload();
    await expect(page.locator('article #desktop-install')).toBeVisible();
    await expect(page.locator('article #desktop')).toHaveAttribute('aria-current', 'location');
    await page.goBack();
    const start = main.locator('#core').getByRole('link', {name: locale.start, exact: true});
    await start.click();
    await expect(page).toHaveURL(new RegExp(`/OptPilot/${locale.prefix}docs/start/?#run-a-comparison-with-core$`));
    const article = page.locator('article');
    await expect(article.locator('#run-a-comparison-with-core')).toBeInViewport();
    await expect(article.locator('#install-core')).toBeVisible();
    await expect(article.locator('#desktop-install')).toBeHidden();
    await expect(article).toContainText('uv sync --python 3.11');
    await expect(article).toContainText(`wafer_fab-${locale.lang}-0.3.0.optpilot`);
    const core = article.locator('section:visible');
    await expect(core.locator('a[href="https://github.com/MINDS-THU/OptPilot/archive/refs/tags/v0.3.0.zip"]')).toBeVisible();
    await expect(core.locator('a[href="https://pypi.org/project/optpilot/0.3.0/"]')).toBeVisible();
    await expect(core.locator(`a[href$="/download/examples-v0.3.0/wafer_fab-${locale.lang}-0.3.0.optpilot"]`)).toBeVisible();
    await expect(core.locator('a[href="https://github.com/MINDS-THU/OptPilot/releases/tag/examples-v0.3.0"]')).toBeVisible();
    await expect(article.locator('pre').filter({hasText: 'register_definition('})).toHaveCount(1);
    await article.locator('summary').filter({hasText: 'first_steps.py'}).click();
    await expect(article).toContainText('python -m catalog.wafer_fab.first_steps "$FAB"');
    const output = article.locator('pre').filter({hasText: /v-[a-f0-9]{8}…/});
    await expect(output).toContainText("['assign_oht', 'dispatch', 'pair_furnace', 'select_stocker']");
    await expect(output).toContainText("['finished']");
    await expect(output).toContainText('on_request');
    await expect(output).toContainText("['choice']");
    await expect(article).toContainText('catalog.wafer_fab.define');
    await article.locator('p a[href="#run-a-local-comparison"]').click();
    await expect(article.locator('#run-a-local-comparison')).toBeInViewport();
    await expect(article).toContainText('python "$FAB/experiment.py" --project fresh-study');
    await expect(article).toContainText('wafer-fab-capacity-task');
    const results = article.locator('section:visible table');
    await expect(results).toContainText('31:04:22');
    await expect(results).toContainText('31:59:14');
    await expect(article.locator('section:visible')).toContainText(/627.*628.*L0058.*V08.*V09/);
    const logs = article.locator('details').filter({hasText: 'capacity.json'});
    await logs.locator('summary').click();
    await expect(logs.locator('pre')).toContainText('assign_oht');
    await expect(logs.locator('pre')).toBeVisible();
    await article.locator('a#desktop').click();
    await expect(article.locator('#desktop-results')).toBeVisible();
    await expect(article.locator('section:visible')).toContainText(locale.lang === 'en'
      ? /Evaluation setup.*Files & code.*Node details.*2:12.*policies.py/ : /评测配置.*文件与代码.*2:12 查看节点.*policies.py/);
    await expect(article.locator('#run-a-local-comparison')).toBeHidden();
    await expect(results).toContainText('31:04:22');
    await page.goBack();
    await expect(article.locator('#run-a-local-comparison')).toBeVisible();
    await expect(article.getByRole('heading', {level: 1})).toBeVisible();
    await expect(article).not.toContainText(/BM25/i);
    const walkthrough = article.locator('a[href$="/#walkthrough"]').first();
    await expect(walkthrough).toContainText('03:00');
    await walkthrough.click();
    await expect(page.locator('#walkthrough video[poster]')).toBeInViewport();

    await page.goto(locale.prefix);
    const reference = main.getByRole('link', {name: locale.reference});
    await expect(reference).toHaveAttribute('href', '/OptPilot/reference/definition-contracts/');
    await reference.click();
    await expect(page).toHaveURL(/\/OptPilot\/reference\/definition-contracts\/$/);
    await expect(page.getByRole('heading', {level: 1})).toBeVisible();
    expect(page.context().pages()).toHaveLength(1);

    await page.goto(locale.prefix);
    const hero = main.getByRole('region', {name: locale.title});
    const download = hero.getByRole('link', {name: locale.download, exact: true});
    const desktopDownload = main.locator('#desktop').getByRole('link', {name: locale.download, exact: true});
    await expect(desktopDownload).toHaveAttribute('href', `/OptPilot/${locale.prefix}docs/demo`);
    await expect(download).toHaveAttribute('href', `/OptPilot/${locale.prefix}docs/demo`);
    await reachWithTab(page, download);
    await page.keyboard.press('Enter');
    await expect(page).toHaveURL(new RegExp(`/OptPilot/${locale.prefix}docs/demo/?$`));
    await expect(article).toContainText('SHA256SUMS.txt');
    await expect(article.locator('#agent-setup summary')).toBeVisible();
    await expect(page.locator(`article a[href$="/releases/tag/v${desktopRelease.version}"]`).last()).toBeVisible();
    expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(await page.evaluate(() => window.innerWidth + 1));
    expect(errors).toEqual([]);

    if (isMobile) {
      await page.locator('.navbar__toggle').click();
    }
    const navbar = page.locator(isMobile ? '.navbar-sidebar' : '.navbar__inner');
    const manual = navbar.getByRole('link', {name: locale.navigationReference});
    await openManual(page, manual);
    await expect(page.locator('footer a[href="/OptPilot/reference/"]')).toHaveAttribute('target', '_blank');
  });

  test(`${locale.lang}: direct links open the right step and expose the matching trial data`, async ({page}) => {
    await page.goto(`${locale.prefix}docs/start#desktop-results`);
    await expect(page.locator('article #desktop-results')).toBeInViewport();
    await expect(page.locator('article #compare-results')).toBeHidden();
    const guide = page.locator('article section:visible');
    for (const file of ['comparison.json', 'five-second.json']) {
      const url = await guide.locator(`a[download][href$="/${file}"]`).getAttribute('href');
      expect(url).toContain(`/media/demos/${locale.lang}/`);
      const response = await page.request.get(url!);
      expect((await response.json()).formal_evaluation).toBe(false);
    }
    await page.goto(`${locale.prefix}docs/start#run-a-comparison-with-core`);
    await expect(page.locator('article #run-a-comparison-with-core')).toBeInViewport();
    await expect(page.locator('article #install-core')).toBeVisible();
    await expect(page.locator('article #desktop-results')).toBeHidden();
  });

  test(`${locale.lang}: article links and feeds follow the published collection`, async ({page, request, isMobile}) => {
    await page.goto(locale.prefix);
    await expect(page.locator('html')).toHaveAttribute('data-has-hydrated', 'true');
    const base = `${locale.prefix}blog/`;
    const index = await request.get(base);
    if (isMobile) await page.locator('.navbar__toggle').click();
    const links = 'a[href$="/blog"], a[href$="/blog/"]';
    const menu = page.locator(isMobile ? '.navbar-sidebar' : '.navbar__inner');
    const expected = index.status() === 404 ? 0 : 1;
    await expect(menu.locator(links)).toHaveCount(expected);
    await expect(page.locator('footer').locator(links)).toHaveCount(expected);
    if (index.status() === 404) {
      for (const path of ['rss.xml', 'atom.xml', 'archive/', 'tags/']) {
        expect((await request.get(base + path)).status(), path).toBe(404);
      }
      return;
    }
    expect(index.ok()).toBe(true);
    for (const feed of ['rss.xml', 'atom.xml']) expect((await request.get(base + feed)).ok()).toBe(true);
    await page.goto(base);
    const rows = page.locator('main article');
    await expect(rows.first()).toBeVisible();
    const topic = page.getByRole('group').getByRole('button').nth(1);
    if (await topic.count()) {
      await topic.click();
      await expect(page).toHaveURL(/\?topic=/);
      await expect(topic).toHaveAttribute('aria-pressed', 'true');
      await expect(rows.first()).toBeVisible();
    }
    await rows.first().locator('h2 a').click();
    await expect(page.locator('article h1')).toBeVisible();
  });

  test(`${locale.lang}: the runtime guide is valid`, async ({page}) => {
    const article = page.locator('article');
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
  await expect(gallery.locator('video[controls]')).toBeInViewport();
  const video = gallery.locator('video[controls]');
  await expect(video).toHaveAttribute('src', /demos\/en\/automated-lab\.mp4$/);
  await chooseChinese(page, isMobile);
  await expect(video).toHaveAttribute('src', /demos\/zh-CN\/automated-lab\.mp4$/);
  await expect(video).toHaveAccessibleName('自动化学实验室');
  await expect(video).toBeInViewport();
  await expect(video.locator('track')).toHaveAttribute('srclang', 'zh-CN');
});
