import {useId} from 'react';
import useDocusaurusContext from '@docusaurus/useDocusaurusContext';
import burst from './burst.json';
import styles from './styles.module.css';

const workflows = ['separate', 'combined'] as const;
const tools = ['resolve', 'aggregate', 'combined'] as const;
const metrics = ['tool_attempts', 'on_time_results', 'valid_results'] as const;
const symbols = {resolve: 'R', aggregate: 'Σ', combined: 'C'};

const range = Math.max(burst.separate.finish, burst.combined.finish, burst.request.deadline);
const ticks = Array.from({length: 5}, (_, index) => range * index / 4);
const percent = (ticks: number) => `${100 * ticks / range}%`;

const copy = {
  en: {
    workload: 'Burst workload',
    request: (id: string) => `Request ${id} · model time`,
    measure: (count: number) => `Across all ${count} requests`,
    separate: 'Separate tools',
    combined: 'Combined tool',
    resolve: 'Account lookup',
    aggregate: 'Usage aggregation',
    combinedTool: 'Combined query',
    waiting: 'Waiting in queue',
    deadline: (tick: number) => `Deadline ${tick}`,
    axis: 'Ticks',
    tool_attempts: 'Tool attempts',
    on_time_results: 'On-time outcomes',
    valid_results: 'Valid outcomes',
    range: (name: string, start: number, finish: number) => `${name}, ticks ${start} to ${finish}`,
    description: (separate: string, combined: string) =>
      `Request ${burst.request.id} arrived at tick ${burst.request.arrival} and was due at tick ${burst.request.deadline}. Separate tools: ${separate}. Combined tool: ${combined}.`,
  },
  zh: {
    workload: '突发请求',
    request: (id: string) => `请求 ${id} · 模型时间`,
    measure: (count: number) => `全部 ${count} 个请求的统计`,
    separate: '拆分工具',
    combined: '合并工具',
    resolve: '识别账户',
    aggregate: '汇总用量',
    combinedTool: '合并查询',
    waiting: '排队等待',
    deadline: (tick: number) => `截止于 ${tick}`,
    axis: '时间步',
    tool_attempts: '工具调用次数',
    on_time_results: '按时完成',
    valid_results: '结果正确',
    range: (name: string, start: number, finish: number) => `${name}发生于第 ${start} 至 ${finish} 步`,
    description: (separate: string, combined: string) =>
      `请求 ${burst.request.id} 在第 ${burst.request.arrival} 步到达，截止时间为第 ${burst.request.deadline} 步。拆分工具方案中，${separate}。合并工具方案中，${combined}。`,
  },
};

export default function AgentWorkflowEvidence() {
  const {i18n} = useDocusaurusContext();
  const labels = i18n.currentLocale === 'zh-CN' ? copy.zh : copy.en;
  const toolLabels = {resolve: labels.resolve, aggregate: labels.aggregate, combined: labels.combinedTool};
  const captionId = useId();
  const segmentDescriptions = workflows.map(workflow => burst[workflow].calls.map(
    ({tool, start, finish}) => labels.range(toolLabels[tool as keyof typeof toolLabels], start, finish),
  ));
  const {request} = burst;

  return (
    <figure className={styles.figure} aria-labelledby={captionId}>
      <figcaption className={styles.header} id={captionId}>
        <strong>{labels.workload}</strong>
        <span>{labels.request(request.id)}</span>
      </figcaption>
      <p className={styles.visuallyHidden}>
        {labels.description(segmentDescriptions[0].join(' · '), segmentDescriptions[1].join(' · '))}
      </p>
      <div className={styles.chart} aria-hidden="true">
        <div className={styles.lanes}>
          <div className={styles.deadline} style={{insetInlineStart: percent(request.deadline)}}>
            <span>{labels.deadline(request.deadline)}</span>
          </div>
          {workflows.map(workflow => {
            const trial = burst[workflow];
            return (
              <div className={styles.lane} key={workflow}>
                <div className={styles.laneName}>{labels[workflow]}</div>
                <div className={styles.track}>
                  {trial.calls.map(({tool, start, finish}, index) => {
                    const previous = trial.calls[index - 1]?.finish ?? request.arrival;
                    const toolName = tool as keyof typeof symbols;
                    return (
                      <div key={index}>
                        {start > previous && (
                          <span className={styles.wait} style={{
                            insetInlineStart: percent(previous),
                            inlineSize: percent(start - previous),
                          }} />
                        )}
                        <span className={`${styles.segment} ${styles[toolName]}`} style={{
                          insetInlineStart: percent(start),
                          inlineSize: percent(finish - start),
                        }}>{symbols[toolName]}</span>
                      </div>
                    );
                  })}
                </div>
              </div>
            );
          })}
        </div>
        <div className={styles.axis}>
          {ticks.map(tick => <span key={tick} style={{insetInlineStart: percent(tick)}}>{tick}</span>)}
        </div>
        <div className={styles.legend}>
          <span className={styles.axisUnit}>{labels.axis}</span>
          <ul>
            <li><span className={styles.waitKey} />{labels.waiting}</li>
            {tools.map(tool => (
              <li key={tool}><span className={styles[tool]}>{symbols[tool]}</span>{toolLabels[tool]}</li>
            ))}
          </ul>
        </div>
      </div>
      <table className={styles.metrics}>
        <caption>{labels.measure(burst.case.requestCount)}</caption>
        <thead>
          <tr>
            <td />
            {workflows.map(workflow => <th key={workflow} scope="col">{labels[workflow]}</th>)}
          </tr>
        </thead>
        <tbody>
          {metrics.map(metric => (
            <tr key={metric}>
              <th scope="row">{labels[metric]}</th>
              {workflows.map(workflow => <td key={workflow}>{burst[workflow][metric]}</td>)}
            </tr>
          ))}
        </tbody>
      </table>
    </figure>
  );
}
