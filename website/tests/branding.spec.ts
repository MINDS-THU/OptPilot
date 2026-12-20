import {expect, test} from '@playwright/test';
import {readFileSync} from 'node:fs';

const mark = readFileSync('static/img/optpilot-mark.svg', 'utf8');

for (const prefix of ['', 'zh-CN/']) {
  test(`OptPilot branding on ${prefix || 'en'}`, async ({page, request}) => {
    await page.goto(prefix);
    const assets = `/OptPilot/${prefix}img/`;
    const logo = page.locator('.navbar__brand .navbar__logo img:visible').first();
    await expect(logo).toHaveAttribute('src', assets + 'optpilot-mark.svg');
    await expect(logo).toHaveAttribute('alt', 'OptPilot');
    await expect(logo).toHaveCSS('filter', 'none');
    await expect.poll(() => logo.evaluate(img => (img as HTMLImageElement).naturalWidth)).toBeGreaterThan(0);
    await expect(page.locator('.footer__copyright')).toContainText('MINDS-THU');
    const icon = assets + 'optpilot-mark.png';
    await expect(page.locator('link[rel="icon"]')).toHaveAttribute('href', icon);
    expect(await (await request.get(icon)).body()).toEqual(readFileSync('static/img/optpilot-mark.png'));
    const card = assets + 'optpilot-social-card.png';
    for (const selector of ['meta[property="og:image"]', 'meta[name="twitter:image"]']) {
      const url = await page.locator(selector).getAttribute('content');
      expect(new URL(url!).pathname).toBe(card);
    }
    const image = await request.get(card);
    expect(image.ok()).toBe(true);
    expect(image.headers()['content-type']).toBe('image/png');
  });
}

test('reference uses the same OptPilot mark as the product site', async ({page, request}) => {
  await page.goto('reference/');
  const icon = new URL('assets/optpilot-mark.svg', page.url()).href;
  await expect(page.locator('link[rel="icon"]')).toHaveJSProperty('href', icon);
  await expect(page.locator('.md-header__button.md-logo img')).toHaveJSProperty('src', icon);
  expect(await (await request.get(icon)).text()).toBe(mark);
});
