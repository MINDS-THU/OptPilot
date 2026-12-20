// Run after updating the site mark or card template, before building both locales.
import {chromium} from '@playwright/test';
import {fileURLToPath} from 'node:url';

const template = new URL('../static/img/optpilot-social-card.svg', import.meta.url);
const output = process.argv[2] ?? fileURLToPath(new URL('optpilot-social-card.png', template));
const browser = await chromium.launch();
try {
  const page = await browser.newPage({viewport: {width: 1200, height: 630}});
  const failures = [];
  page.on('requestfailed', request => failures.push(request.url()));
  await page.goto(template.href);
  await page.locator('image').evaluate(image => {
    if (!image.href.baseVal.endsWith('optpilot-mark.svg')) throw new Error('Missing OptPilot mark');
  });
  if (failures.length) throw new Error('Missing card assets ' + failures.join(', '));
  await page.screenshot({path: output});
} finally {
  await browser.close();
}
