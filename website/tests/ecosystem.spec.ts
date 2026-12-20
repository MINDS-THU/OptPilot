import {expect, test} from '@playwright/test';

for (const locale of [
  {
    prefix: '', title: 'Where OptPilot fits', nav: 'Where it fits',
    levels: ['System design', 'Planning & scheduling', 'Execution & control'],
    domains: [
      {decisions: ['agent loop', 'token budgets', 'Agent Skills'], metric: 'Success rate'},
      {decisions: ['model updates', 'shared instruments', 'quality checks'], metric: 'Repeatability'},
      {decisions: ['production lines', 'batches', 'process parameters'], metric: 'Throughput'},
      {decisions: ['capacities', 'operating reserves', 'grid frequency'], metric: 'Emissions'},
    ],
  },
  {
    prefix: 'zh-CN/', title: 'OptPilot 在复杂系统中的作用', nav: '项目定位',
    levels: ['系统设计', '计划与调度', '执行与控制'],
    domains: [
      {decisions: ['控制循环', 'Token 预算', 'Skills'], metric: '任务成功率'},
      {decisions: ['反馈机制', '仪器时段', '质控结果'], metric: '结果重复性'},
      {decisions: ['产线布局', '机台和时段', '加工参数'], metric: '单位时间产量'},
      {decisions: ['选址和容量', '备用容量', '调频信号'], metric: '碳排放量'},
    ],
  },
]) {
  test(`${locale.title}: navigate the guide and find supported connections`, async ({page, isMobile}) => {
    if (!isMobile) await page.setViewportSize({width: 997, height: 840});
    await page.goto(locale.prefix || './');
    await expect(page.locator('html')).toHaveAttribute('data-has-hydrated', 'true');
    await page.locator('main a[href*="/docs/ecosystem"]').click();
    const article = page.locator('article');
    await expect(article.getByRole('heading', {name: locale.title, level: 1})).toBeVisible();
    if (!isMobile) {
      await expect(page.locator('.navbar__inner .navbar__link--active')).toHaveAttribute('href', /docs\/ecosystem\/?$/);
      await expect(page.locator('.navbar__inner .navbar__link--active')).toHaveText(locale.nav);
      const logo = page.locator('.navbar__brand').first();
      expect(await logo.evaluate(el => el.clientWidth >= el.scrollWidth)).toBe(true);
    }

    await expect(page.locator('footer a[href*="/docs/ecosystem"]')).toHaveText(locale.nav);
    for (const section of ['domains', 'shared-tools', 'connections']) {
      await expect(article.locator(`h2#${section}`)).toBeVisible();
    }
    for (const section of ['agents', 'lab', 'industry', 'power', 'kubernetes', 'simulation', 'optimization', 'tracking']) {
      await expect(article.locator(`h3#${section}`)).toBeVisible();
    }
    await expect(article.locator('#agent-workflows')).toHaveCount(1);
    await expect(article.locator('a[href*="agent-tool-workflow"], a[href*="/docs/scenes"]')).toHaveCount(0);
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);

    const guide = 'docs/ecosystem/';
    await page.goto(locale.prefix + guide + '#kubernetes');
    await expect(article.locator('#kubernetes')).toBeInViewport();
    await article.locator('a[href="/OptPilot/reference/external-results/"]').click();
    await expect(page).toHaveURL(/\/OptPilot\/reference\/external-results\/$/);
    await expect(page.locator('.md-content h1')).toContainText('Harbor');
  });

  test(`${locale.title}: explore decisions and metrics by domain`, async ({page, isMobile}) => {
    if (isMobile) await page.setViewportSize({width: 320, height: 760});
    await page.goto(locale.prefix + 'docs/ecosystem/');
    await expect(page.locator('html')).toHaveAttribute('data-has-hydrated', 'true');
    const map = page.getByRole('figure');
    const systems = map.getByRole('radio');
    await expect(systems).toHaveCount(locale.domains.length);
    await expect(systems.first()).toBeChecked();
    await expect(map.locator('dd').first()).toContainText(locale.prefix
      ? /控制循环.*状态管理.*协作机制/
      : /agent loop.*state management.*coordination/);
    await expect(map.locator('dd').last()).toContainText(locale.prefix
      ? /Skills.*工具.*记忆/
      : /Agent Skills.*tool.*memory/);

    for (const [index, terms] of locale.domains.entries()) {
      await map.locator('label').nth(index).click();
      await expect(systems.nth(index)).toBeChecked();
      await expect(map.locator('dt')).toHaveText(locale.levels);
      await expect(map.locator('dd')).toContainText(terms.decisions);
      await expect(map.getByText(terms.metric, {exact: true})).toBeVisible();
      await expect(map.getByText(/可选工具举例|Optional tools/)).toHaveCount(0);
      expect(await map.evaluate(el => el.scrollWidth <= el.clientWidth)).toBe(true);
      expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
    }
    await systems.last().focus();
    await page.keyboard.press('ArrowRight');
    await expect(systems.first()).toBeChecked();
    await expect(map.getByText(locale.domains[0].metric)).toBeVisible();
  });
}
