import {useId, useRef, useState, type KeyboardEvent, type ReactNode} from 'react';
import Link from '@docusaurus/Link';
import Translate, {translate} from '@docusaurus/Translate';
import useBaseUrl from '@docusaurus/useBaseUrl';

import burst from '../AgentWorkflowEvidence/burst.json';
import styles from './styles.module.css';

const workflows = ['separate', 'combined'] as const;
type Workflow = typeof workflows[number];
type Station = 'queue' | 'resolve' | 'aggregate' | 'combined' | 'verify';

const routes: Record<Workflow, string> = {
  separate: 'M 81 101 H 104 C 128 101 130 50 155 50 H 487 C 512 50 514 101 538 101 H 559',
  combined: 'M 81 101 H 104 C 128 101 130 152 155 152 H 487 C 512 152 514 101 538 101 H 559',
};

function StationIcon({station}: {station: Station}) {
  const shape: Record<Station, ReactNode> = {
    queue: <><rect x="4" y="5" width="16" height="4" rx="1"/><path d="M4 13h16M4 18h16M4 13h3M4 18h3"/></>,
    resolve: <><circle cx="10.5" cy="10.5" r="4.5"/><path d="m14 14 4.5 4.5M9 10.5h3m-1.5-1.5v3"/></>,
    aggregate: <><path d="M4.5 19.5h15m-12-3v-4m4.5 4v-8m4.5 8v-12"/><path d="M4.5 7.5h4"/></>,
    combined: <><rect x="4" y="5" width="16" height="14" rx="2"/><path d="M4 9h16m-11 3 2 2-2 2m4 0h3"/></>,
    verify: <><path d="M12 3.5 19.5 7v4.5c0 3.4-2.7 6.7-7.5 9-4.8-2.3-7.5-5.6-7.5-9V7L12 3.5Z"/><path d="m8.8 12 2.2 2.2 4.2-4.2"/></>,
  };

  return <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.45" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">{shape[station]}</svg>;
}

function Diagram({workflow}: {workflow: Workflow}) {
  const id = useId();
  return (
    <div className={styles.diagram} aria-hidden="true">
      <svg className={styles.routeDrawing} viewBox="0 0 640 202" preserveAspectRatio="none">
        <defs>
          <linearGradient id={id} x1="0%" x2="100%" y1="0%" y2="0%">
            <stop offset="0%" stopColor="#b8a0f4"/>
            <stop offset="48%" stopColor="#d0bcff"/>
            <stop offset="100%" stopColor="#a8e7d2"/>
          </linearGradient>
        </defs>
        <path className={styles.guide} d="M 60 0 V 202 M 580 0 V 202 M 0 101 H 640"/>
        {workflows.map(route => (
          <g key={route} className={styles.route} data-active={route === workflow}>
            <path className={styles.halo} d={routes[route]} stroke={`url(#${id})`} />
            <path className={styles.trace} d={routes[route]} stroke={`url(#${id})`} />
            <path className={styles.arrow} d={route === 'separate' ? 'm 315 46 5 4 -5 4' : 'm 450 148 5 4 -5 4'} />
          </g>
        ))}
        <path className={styles.feeder} d="M 0 86 H 26 L 41 101 H 81 M 0 101 H 81 M 0 116 H 26 L 41 101 M 559 101 H 640"/>
        <circle className={styles.junction} cx="105" cy="101" r="3.5"/>
        <circle className={styles.junction} cx="537" cy="101" r="3.5"/>
      </svg>
      <span className={`${styles.endpoint} ${styles.queue}`}>
        <span className={styles.endpointIcon}><StationIcon station="queue" /></span>
        <span><Translate id="home.workflow.queue">Request queue</Translate></span>
      </span>
      <span className={`${styles.station} ${styles.lookup}`} data-active={workflow === 'separate'}>
        <StationIcon station="resolve" /><Translate id="home.workflow.lookup">Account lookup</Translate>
      </span>
      <span className={`${styles.station} ${styles.aggregate}`} data-active={workflow === 'separate'}>
        <StationIcon station="aggregate" /><Translate id="home.workflow.aggregate">Usage aggregation</Translate>
      </span>
      <span className={`${styles.station} ${styles.combined}`} data-active={workflow === 'combined'}>
        <StationIcon station="combined" /><Translate id="home.workflow.query">Combined query</Translate>
      </span>
      <span className={`${styles.endpoint} ${styles.verify}`}>
        <span className={styles.endpointIcon}><StationIcon station="verify" /></span>
        <span><Translate id="home.workflow.verify">Verify results</Translate></span>
      </span>
    </div>
  );
}

export default function HeroWorkflow() {
  const [workflow, setWorkflow] = useState<Workflow>('separate');
  const controls = useRef<Array<HTMLButtonElement | null>>([]);
  const id = useId();
  const evidenceUrl = useBaseUrl('/blog/agent-workflow-evidence');
  const data = burst[workflow];
  const {requestCount} = burst.case;
  const labels = {
    separate: translate({id: 'home.workflow.separate', message: 'Separate tools'}),
    combined: translate({id: 'home.workflow.combined', message: 'Combined tool'}),
  };

  function onControlKey(event: KeyboardEvent<HTMLButtonElement>) {
    const index = event.key === 'Home' ? 0
      : event.key === 'End' ? workflows.length - 1
      : ['ArrowLeft', 'ArrowRight'].includes(event.key) ? 1 - workflows.indexOf(workflow)
      : undefined;
    if (index === undefined) return;
    event.preventDefault();
    setWorkflow(workflows[index]);
    controls.current[index]?.focus();
  }

  return (
    <figure className={styles.figure} aria-labelledby={id + '-caption'}>
      <figcaption className={styles.header}>
        <div>
          <span className={styles.kicker}><Translate id="home.workflow.kicker">From an evaluated project</Translate></span>
          <strong className={styles.title} id={id + '-caption'}><Translate id="home.workflow.title">Reporting agent</Translate></strong>
        </div>
        <div className={styles.toggles} role="tablist" aria-label={translate({id: 'home.workflow.control', message: 'Tool workflow'})}>
          {workflows.map((option, index) => (
            <button type="button" className={styles.toggle}
              role="tab" id={id + '-' + option} key={option}
              aria-selected={option === workflow} aria-controls={id + '-panel-' + option}
              tabIndex={option === workflow ? 0 : -1}
              ref={element => {controls.current[index] = element;}}
              onClick={() => setWorkflow(option)} onKeyDown={onControlKey}>
              {labels[option]}
            </button>
          ))}
        </div>
      </figcaption>
      {workflows.map(option => (
        <div key={option} id={id + '-panel-' + option} role="tabpanel" tabIndex={0}
          aria-labelledby={id + '-' + option} hidden={option !== workflow}>
          {option === workflow && <>
            <Diagram workflow={workflow} />
            <p className={styles.srOnly}>
              {workflow === 'separate'
                ? <Translate id="home.workflow.separatePath">Queued requests look up an account, aggregate its usage, then pass to result verification.</Translate>
                : <Translate id="home.workflow.combinedPath">Queued requests run a combined query, then pass to result verification.</Translate>}
            </p>
            <dl className={styles.metrics}>
              <div>
                <dt><Translate id="home.workflow.attempts">Tool attempts</Translate></dt>
                <dd>{data.tool_attempts}</dd>
              </div>
              <div>
                <dt><Translate id="home.workflow.onTime">On time</Translate></dt>
                <dd>{data.on_time_results}<span>/{requestCount}</span></dd>
              </div>
              <div>
                <dt><Translate id="home.workflow.valid">Correct results</Translate></dt>
                <dd>{data.valid_results}<span>/{requestCount}</span></dd>
              </div>
            </dl>
          </>}
        </div>
      ))}
      <div className={styles.footer}>
        <span><Translate id="home.workflow.conditions" values={{count: requestCount}}>{'Same burst · {count} requests'}</Translate></span>
        <Link href={evidenceUrl}>
          <Translate id="home.workflow.evidence">View the call traces</Translate> <span aria-hidden="true">↗</span>
        </Link>
      </div>
    </figure>
  );
}
