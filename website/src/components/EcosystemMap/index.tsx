import {useState} from 'react';
import useBaseUrl from '@docusaurus/useBaseUrl';
import useDocusaurusContext from '@docusaurus/useDocusaurusContext';
import {Agents, Discovery, Manufacturing, Power} from './SystemDrawings';
import styles from './styles.module.css';

const drawings = [Agents, Discovery, Manufacturing, Power];

type Domain = {
  name: string;
  interaction: string;
  decisions: [design: string, planning: string, execution: string];
  measures: string[];
};

const domains: Record<'zh' | 'en', Domain[]> = {
  zh: [
    {
      name: '智能体系统',
      interaction: '多个智能体并行探索时，把所有分支的执行轨迹都放进上下文，留给当前任务的空间就会变少。只传结论又可能遗漏其他分支需要的中间结果。',
      decisions: [
        '设计智能体的控制循环、状态管理与协作机制',
        '决定哪些子任务并行执行，分配时间和 Token 预算',
        '改进 Skills、工具实现和记忆模块',
      ],
      measures: ['任务成功率', '端到端时延', '每项任务的成本'],
    },
    {
      name: '自动科学发现系统',
      interaction: '实验结果会影响下一轮优先验证哪些假设，仪器排程和复测要求则影响何时能拿到结果。',
      decisions: [
        '设计实验、测量与模型更新之间的反馈机制',
        '选择本轮实验条件，安排共享仪器时段',
        '根据质控结果调整测量参数或复测',
      ],
      measures: ['达到目标所需时间', '实验成本', '结果重复性'],
    },
    {
      name: '生产制造系统',
      interaction: '产线布局影响工序之间的转运时间，进而限制哪些生产计划能按时完成。',
      decisions: [
        '设计产线布局，配置加工与转运设备',
        '确定加工顺序，为各批次分配机台和时段',
        '根据在线检测结果调整加工参数',
      ],
      measures: ['准时交付率', '生产周期', '单位时间产量'],
    },
    {
      name: '电力系统',
      interaction: '储能的充放电计划会改变后续时段可用的电量，进而影响机组调度。',
      decisions: [
        '确定电源与储能的选址和容量，规划输电网扩建',
        '安排机组启停，制定发电计划并预留备用容量',
        '响应调频信号，调节机组出力和储能充放电',
      ],
      measures: ['投资与运行成本', '供电可靠性', '碳排放量'],
    },
  ],
  en: [
    {
      name: 'Agentic AI systems',
      interaction: 'Giving each agent the full traces of all parallel branches can fill its context window. Sharing only conclusions can hide useful intermediate results.',
      decisions: [
        'Design the agent loop, state management and coordination between agents',
        'Choose which subtasks run in parallel and allocate time and token budgets',
        'Improve Agent Skills, tool implementations and memory modules',
      ],
      measures: ['Success rate', 'End-to-end latency', 'Cost per task'],
    },
    {
      name: 'Automated scientific discovery',
      interaction: 'Results guide which hypotheses to test next. Instrument schedules and repeat measurements affect when those results are available.',
      decisions: [
        'Design the feedback loop linking experiments, measurements and model updates',
        'Select experimental conditions and schedule shared instruments',
        'Adjust measurement settings or repeat tests based on quality checks',
      ],
      measures: ['Time to target', 'Experiment cost', 'Repeatability'],
    },
    {
      name: 'Manufacturing',
      interaction: 'Line layout affects transfer times between operations, changing which production schedules can meet deadlines.',
      decisions: [
        'Lay out production lines and select processing and transport equipment',
        'Sequence operations and assign batches to machines and time slots',
        'Tune process parameters using in-line measurements',
      ],
      measures: ['On-time delivery', 'Production lead time', 'Throughput'],
    },
    {
      name: 'Power systems',
      interaction: 'Charging and discharging schedules affect how much energy is available later, which changes how generators are dispatched.',
      decisions: [
        'Choose sites and capacities for generation and storage, plan grid expansion',
        'Plan unit commitment, generation and operating reserves',
        'Adjust generation and storage power to regulate grid frequency',
      ],
      measures: ['Investment and operating costs', 'Supply reliability', 'Emissions'],
    },
  ],
};

export default function EcosystemMap() {
  const zh = useDocusaurusContext().i18n.currentLocale === 'zh-CN';
  const systems = domains[zh ? 'zh' : 'en'];
  const mark = useBaseUrl('/img/optpilot-mark.svg');
  const [index, setIndex] = useState(0);
  const domain = systems[index];
  const levels = zh
    ? ['系统设计', '计划与调度', '执行与控制']
    : ['System design', 'Planning & scheduling', 'Execution & control'];
  const steps = zh
    ? ['定义任务', '设计方案', '比较结果']
    : ['Define the task', 'Develop solutions', 'Compare outcomes'];

  return (
    <figure className={styles.map} aria-label={zh ? '用 OptPilot 比较复杂系统中的决策' : 'Comparing decisions in complex systems with OptPilot'}>
      <div className={styles.heading}>
        <strong>{zh ? '复杂系统举例' : 'Examples of complex systems'}</strong>
        <span>{zh ? '切换领域，对比三个层次的决策' : 'Select a system to see decisions at three levels'}</span>
      </div>
      <div className={styles.systems} role="radiogroup" aria-label={zh ? '选择领域' : 'Choose a domain'}>
        {systems.map(({name}, i) => {
          const Illustration = drawings[i];
          return (
            <label key={name} className={styles.system} data-active={i === index}>
              <input type="radio" name="system-domain" value={i} checked={i === index} onChange={() => setIndex(i)} />
              <Illustration />
              <span>{name}</span>
            </label>
          );
        })}
      </div>

      <div aria-live="polite" aria-atomic="true">
        <div className={styles.interaction}>
          <strong>{domain.name}</strong><span>{domain.interaction}</span>
        </div>
        <div className={styles.flow}>
          <div>
            <strong>{zh ? '可以优化什么' : 'What to optimize'}</strong>
            <dl className={styles.decisions}>
              {levels.map((level, i) => (
                <div key={level}><dt>{level}</dt><dd>{domain.decisions[i]}</dd></div>
              ))}
            </dl>
          </div>
          <div>
            <strong>{zh ? '如何衡量整体表现' : 'System-wide metrics'}</strong>
            <ul className={styles.measures}>
              {domain.measures.map(metric => <li key={metric}>{metric}</li>)}
            </ul>
          </div>
        </div>
      </div>

      <div className={styles.pilot}>
        <div className={styles.brand}>
          <img alt="" src={mark} width="36" height="36" />OptPilot
        </div>
        {steps.map(step => <strong key={step}>{step}</strong>)}
      </div>
    </figure>
  );
}
