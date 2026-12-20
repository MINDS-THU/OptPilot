import {translate} from '@docusaurus/Translate';
import Sketch from './Sketch';
import s from './diagrams.module.css';

export default function AgentArchitecture() {
  return (
    <svg className={s.diagram} viewBox="0 0 420 356" role="img" strokeLinecap="round" strokeLinejoin="round"
      aria-label={translate({id: 'agents.alt', message: 'Agent processes share time, tokens and compute. Model and tool outputs go into the full record. Each model call uses only the selected content that fits in its context window.'})}>
      <g textAnchor="middle">
        <Sketch name="time" x={42} y={0} width={46} height={51} />
        <Sketch name="tokens" x={161} y={3} width={98} height={48} />
        <Sketch name="compute" x={316} y={0} width={78} height={51} />
        <text x="65" y="68" className={s.label}>{translate({id: 'agents.time', message: 'Time'})}</text>
        <text x="210" y="68" className={s.label}>{translate({id: 'agents.tokens', message: 'Tokens'})}</text>
        <text x="355" y="68" className={s.label}>{translate({id: 'agents.compute', message: 'Compute'})}</text>
        <path className={s.hairline} d="M65 74v10h86M355 74v10h-86" />
        <text x="210" y="89" className={s.link}>{translate({id: 'agents.allocate', message: 'Set budgets'})}</text>
        <path className={s.control} d="M210 95v5H100v9m-4-5 4 5 4-5" />
        <text x="100" y="128" className={s.label}>{translate({id: 'agents.processes', message: 'Agent processes'})}</text>
        <text x="320" y="128" className={s.label}>{translate({id: 'agents.windows', message: 'LLM context windows'})}</text>
      </g>
      <Sketch name="processes" x={26} y={135} width={173} height={69} />
      <Sketch name="contexts" x={229} y={136} width={183} height={63} />
      {[155, 168, 181].map((y, i) => (
        <text key={y} x="3" y={y} dominantBaseline="central" className={s.process}>P{i + 1}</text>
      ))}
      <path className={s.control} d="M222 148l-19 7m4-6-4 6 6 2M222 168h-19m5-4-5 4 5 4M222 188l-19-7m6-2-6 2 4 6" />
      <g textAnchor="middle">
        <path className={s.control} d="M100 206v11m-4-5 4 5 4-5M320 217v-11m-4 5 4-5 4 5M100 243v11m-4-5 4 5 4-5M320 254v-11m-4 5 4-5 4 5" />
        <text x="100" y="236" className={s.link}>{translate({id: 'agents.invoke', message: 'Log model and tool outputs'})}</text>
        <text x="320" y="236" className={s.link}>{translate({id: 'agents.select', message: 'Retrieve or summarize'})}</text>
        <Sketch name="archive" x={39} y={255} width={342} height={56} />
        <text x="210" y="327" className={s.label}>{translate({id: 'agents.record', message: 'Full system record'})}</text>
        <text x="210" y="349" className={s.detail}>{translate({id: 'agents.contents', message: 'Messages, files, traces, raw tool outputs'})}</text>
      </g>
    </svg>
  );
}
