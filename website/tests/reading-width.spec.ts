import {expect, test, type Locator} from '@playwright/test';

const edges = (locator: Locator) => locator.evaluateAll(elements => elements.map(element => {
  const {left, right} = element.getBoundingClientRect();
  return [Math.round(left), Math.round(right)];
}));

const titleRule = (title: Locator) => title.evaluate(element => {
  const rule = getComputedStyle(element, '::before');
  const title = element.getBoundingClientRect();
  const text = document.createRange();
  text.selectNodeContents(element);
  return {
    top: title.top + parseFloat(rule.top),
    firstLine: text.getClientRects()[0].top,
    width: rule.width,
    height: rule.height,
    background: rule.backgroundImage,
  };
});

for (const prefix of ['', 'zh-CN/']) {
  test((prefix || 'en') + ' keeps the same reading column across guides and pages', async ({page, isMobile}) => {
    if (!isMobile) await page.setViewportSize({width: 1440, height: 900});
    await page.goto(prefix + 'docs/start/');
    const paths = page.locator('nav:has(#run-a-comparison-with-core)');
    await expect(paths).toBeVisible();
    const [column] = await edges(paths);
    const guideRule = await titleRule(page.locator('main h1'));
    expect(guideRule.background).toContain('linear-gradient');
    expect(parseFloat(guideRule.height)).toBeGreaterThan(0);

    for (const id of ['run-a-comparison-with-core', 'desktop']) {
      await paths.locator('#' + id).click();
      const section = page.locator('section[aria-labelledby="' + id + '"]');
      await expect(section).toBeVisible();
      const blocks = await edges(section.locator(':scope > :is(h2, p, ol, blockquote, details, .theme-code-block), table'));
      expect(blocks.length).toBeGreaterThan(5);
      for (const block of blocks) expect(block).toEqual(column);
    }

    const routes = ['docs/scenes/', 'docs/ecosystem/', 'docs/demo/'];
    if (await page.locator('footer a[href$="/blog"], footer a[href$="/blog/"]').count()) {
      routes.push('blog/');
    }
    for (const route of routes) {
      await page.goto(prefix + route);
      if (route.startsWith('docs/')) {
        const heading = page.locator('main h1');
        expect(await titleRule(heading), route).toEqual(guideRule);
        if (isMobile && route !== 'docs/demo/') {
          const contents = page.locator('.theme-doc-toc-mobile');
          await expect(contents).toBeVisible();
          const title = await heading.boundingBox();
          expect((await contents.boundingBox())!.y).toBeGreaterThanOrEqual(title!.y + title!.height);
          await contents.getByRole('button').click();
          await expect(contents.getByRole('link').first()).toBeVisible();
          expect(await titleRule(heading), route).toEqual(guideRule);
        }
      }
      const blocks = await edges(page.locator('main h1, .theme-doc-markdown > p, .theme-blog-markdown > p'));
      expect(blocks.length, route).toBeGreaterThan(0);
      for (const block of blocks) expect(block, route).toEqual(column);
      expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), route).toBe(true);
    }
  });
}
