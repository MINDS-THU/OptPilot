import {translate} from '@docusaurus/Translate';
import Sketch from './Sketch';
import s from './diagrams.module.css';

export default function DiscoveryCycle() {
  const steps = [
    {sketch: 'samples', title: translate({id: 'lab.design', message: 'Scientific decisions'}),
      detail: translate({id: 'lab.design.detail', message: 'Samples, variables and quality criteria'}),
      output: translate({id: 'lab.design.output', message: 'Requirements and time windows'})},
    {sketch: 'workflow', title: translate({id: 'lab.flow', message: 'Workflow design'}),
      detail: translate({id: 'lab.flow.detail', message: 'Set steps, dependencies and branches'}),
      output: translate({id: 'lab.flow.output', message: 'Workflow of standard operations'})},
    {sketch: 'schedule', title: translate({id: 'lab.schedule', message: 'Parallel scheduling'}),
      detail: translate({id: 'lab.schedule.detail', message: 'Share instruments across experiments'}),
      output: translate({id: 'lab.schedule.output', message: 'Instrument bookings and run order'})},
    {sketch: 'execution', output: undefined, title: translate({id: 'lab.execute', message: 'Execution and control'}),
      detail: translate({id: 'lab.execute.detail', message: 'Run devices and verify handoffs'})},
  ] as const;
  return (
    <svg className={s.diagram + ' ' + s.discovery} viewBox="0 0 420 356" role="img" strokeLinecap="round" strokeLinejoin="round"
      aria-label={translate({id: 'lab.cycle', message: 'Scientific decisions lead to workflows, schedules and instrument actions. Observed results and conditions inform the next experiment.'})}>
      <path d="M40 320H23q-9 0-9-9V273M14 83V47q0-9 9-9h16m-6-5 6 5-6 5" className={s.control} />
      <g className={s.feedback} transform="translate(14 178) rotate(-90)">
        <text textAnchor="middle" dominantBaseline="central" className={s.link}>{translate({id: 'lab.feedback', message: 'Results and conditions'})}</text>
      </g>
      {steps.map(({sketch, title, detail, output}, index) => (
        <g key={title} transform={`translate(0 ${3 + index * 94})`}>
          <Sketch name={sketch} x={36} y={0} width={118} height={70} />
          <text className={s.title} x="163" y="24">{title}</text>
          <text className={s.detail} x="163" y="48">{detail}</text>
          {output && <>
            <path className={s.control} d="M95 72v17m-4-5 4 5 4-5" />
            <path className={s.hairline} d="M96 79h57" />
            <text className={s.link} x="163" y="83">{output}</text>
          </>}
        </g>
      ))}
    </svg>
  );
}
