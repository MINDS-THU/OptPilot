import {expect, test} from '@playwright/test';

const notes = [
  {prefix: '', title: 'The queue behind a reporting agent', workload: 'Burst workload',
    measures: 'Across all 8 requests', attempts: 'Tool attempts', onTime: 'On-time outcomes',
    correct: 'Valid outcomes', deadline: 'was due at tick 6', guide: 'Run the Study and inspect the saved report'},
  {prefix: 'zh-CN/', title: '报表智能体的工具队列', workload: '突发请求',
    measures: '全部 8 个请求的统计', attempts: '工具调用次数', onTime: '按时完成',
    correct: '结果正确', deadline: '截止时间为第 6 步', guide: '运行 Study 并检查保存的报告（英文）'},
];

for (const note of notes) {
  test(`${note.title} displays the exported evidence without horizontal overflow`, async ({page}, info) => {
    await page.goto(`${note.prefix}blog/`);
    await page.getByRole('link', {name: note.title, exact: true}).first().click();
    await expect(page).toHaveURL(new RegExp(`/OptPilot/${note.prefix}blog/agent-workflow-evidence/?$`));
    const article = page.getByRole('article');
    await expect(article.getByRole('heading', {name: note.title, level: 1})).toBeVisible();
    const figure = article.getByRole('figure', {name: new RegExp(note.workload)});
    await expect(figure.getByText(note.deadline, {exact: false})).toBeVisible();
    const table = figure.getByRole('table', {name: note.measures});
    for (const [label, expected] of [[note.attempts, ['15', '8']], [note.onTime, ['5', '1']], [note.correct, ['8', '8']]] as const) {
      const row = table.getByRole('row').filter({has: page.getByRole('rowheader', {name: label})});
      await expect(row.getByRole('cell')).toHaveText([...expected]);
    }
    await expect(article.getByRole('link', {name: note.guide})).toHaveAttribute('href', '/OptPilot/reference/agent-tool-workflow/');
    const viewport = page.viewportSize()!;
    const bounds = (await figure.boundingBox())!;
    expect(bounds.x).toBeGreaterThanOrEqual(0);
    expect(bounds.x + bounds.width).toBeLessThanOrEqual(viewport.width);
    expect(await figure.evaluate(element => element.scrollWidth)).toBeLessThanOrEqual(Math.ceil(bounds.width));
    await page.screenshot({path: info.outputPath('agent-workflow-note.png'), fullPage: true});
  });
}
