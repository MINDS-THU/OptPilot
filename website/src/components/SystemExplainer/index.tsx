import {useId, useRef, useState, type KeyboardEvent, type ReactNode} from 'react';
import Translate, {translate} from '@docusaurus/Translate';
import styles from './styles.module.css';

type DomainId = 'agents' | 'power' | 'network' | 'production';
type LevelId = 'design' | 'operations' | 'execution';

type Domain = {
  id: DomainId;
  name: string;
  choices: [string, string, string];
  detail: [string, string, string];
};

function systemDomains(): Domain[] {
  return [
    {
      id: 'agents',
      name: translate({id: 'systemModel.domain.agents', message: 'Agent systems'}),
      choices: [
        translate({id: 'systemModel.agent.design', message: 'Tool access and workflow'}),
        translate({id: 'systemModel.agent.operations', message: 'Request routing and concurrency'}),
        translate({id: 'systemModel.agent.execution', message: 'Tool calls and recovery'}),
      ],
      detail: [
        translate({id: 'systemModel.agent.designDetail', message: 'The workflow defines the tools a request can reach and which steps depend on the output of others.'}),
        translate({id: 'systemModel.agent.operationsDetail', message: 'Route requests to available workers. A concurrency limit changes the queue and the resources each step can use.'}),
        translate({id: 'systemModel.agent.executionDetail', message: 'A tool call can complete, fail, or time out. A retry spends capacity and may change how the next request is routed.'}),
      ],
    },
    {
      id: 'power',
      name: translate({id: 'systemModel.domain.power', message: 'Power systems'}),
      choices: [
        translate({id: 'systemModel.power.design', message: 'Grid topology and storage'}),
        translate({id: 'systemModel.power.operations', message: 'Dispatch and reserve schedules'}),
        translate({id: 'systemModel.power.execution', message: 'Power setpoints and response'}),
      ],
      detail: [
        translate({id: 'systemModel.power.designDetail', message: 'Network connections and storage capacity define where power can flow and which resources can absorb a change in demand.'}),
        translate({id: 'systemModel.power.operationsDetail', message: 'Allocate generation and reserves across time while keeping flows and resource limits in view.'}),
        translate({id: 'systemModel.power.executionDetail', message: 'Controllers adjust setpoints as conditions change. The observed response informs the next dispatch.'}),
      ],
    },
    {
      id: 'network',
      name: translate({id: 'systemModel.domain.network', message: 'Communication networks'}),
      choices: [
        translate({id: 'systemModel.network.design', message: 'Links and edge placement'}),
        translate({id: 'systemModel.network.operations', message: 'Traffic routing and admission'}),
        translate({id: 'systemModel.network.execution', message: 'Rate control and retransmission'}),
      ],
      detail: [
        translate({id: 'systemModel.network.designDetail', message: 'Link capacity and edge placement determine the paths available to different traffic classes.'}),
        translate({id: 'systemModel.network.operationsDetail', message: 'Admission and routing rules allocate those paths across traffic classes as load shifts.'}),
        translate({id: 'systemModel.network.executionDetail', message: 'Rate adjustments and retransmissions affect loss, queue occupancy, and the next routing decision.'}),
      ],
    },
    {
      id: 'production',
      name: translate({id: 'systemModel.domain.production', message: 'Production systems'}),
      choices: [
        translate({id: 'systemModel.production.design', message: 'Layout and equipment capacity'}),
        translate({id: 'systemModel.production.operations', message: 'Dispatch and shared resources'}),
        translate({id: 'systemModel.production.execution', message: 'Motion and equipment handoffs'}),
      ],
      detail: [
        translate({id: 'systemModel.production.designDetail', message: 'The layout sets the routes and transfer points available to work in progress.'}),
        translate({id: 'systemModel.production.operationsDetail', message: 'Dispatch decisions assign jobs to equipment and reserve shared transport at specific times.'}),
        translate({id: 'systemModel.production.executionDetail', message: 'A completed or blocked handoff changes which jobs and equipment the scheduler can use next.'}),
      ],
    },
  ];
}

const designs: Record<DomainId, ReactNode> = {
  agents: <>
    <path d="M7 20h18m11 0h14m0 0 12-11m-12 11 12 11"/>
    <rect x="2" y="15" width="10" height="10" rx="2"/>
    <rect x="25" y="15" width="12" height="10" rx="2"/>
    <circle cx="65" cy="8" r="3"/><circle cx="65" cy="32" r="3"/>
  </>,
  power: <>
    <path d="M10 11h40l10 19H24L10 11zm14 19L50 11"/>
    <circle cx="10" cy="11" r="4"/><circle cx="50" cy="11" r="4"/>
    <circle cx="24" cy="30" r="4"/><circle cx="60" cy="30" r="4"/>
  </>,
  network: <>
    <path d="M10 20 25 8h23l13 12-13 12H25zm15-12v24m23-24v24M25 8l23 24"/>
    <circle cx="10" cy="20" r="3"/><circle cx="25" cy="8" r="3"/><circle cx="25" cy="32" r="3"/>
    <circle cx="48" cy="8" r="3"/><circle cx="48" cy="32" r="3"/><circle cx="61" cy="20" r="3"/>
  </>,
  production: <>
    <path d="M12 12h18v16h19m-19-16h20"/>
    <rect x="3" y="7" width="10" height="10" rx="2"/>
    <rect x="49" y="7" width="13" height="10" rx="2"/><rect x="49" y="23" width="13" height="10" rx="2"/>
  </>,
};

function LevelGlyph({domain, level}: {domain: DomainId; level: LevelId}): ReactNode {
  return (
    <svg viewBox="0 0 72 40" aria-hidden="true" className={styles.levelGlyph} focusable="false">
      <g fill="none" stroke="currentColor" strokeWidth={1.55} strokeLinecap="round" strokeLinejoin="round">
        {level === 'design' && designs[domain]}
        {level === 'operations' && <>
          <path opacity=".6" d="M4 9h63M4 21h63M4 33h63"/>
          <rect x="9" y="6" width="17" height="6" rx="2"/>
          <rect x="31" y="18" width="17" height="6" rx="2"/>
          <rect x="49" y="30" width="11" height="6" rx="2"/>
          <path d="M23 12v6h13m10 6v6h7"/>
        </>}
        {level === 'execution' && <>
          <path opacity=".6" d="M4 33h63"/>
          <path d="M5 26h10v-8h12v6h11V12h13v5h14"/>
          <circle cx="38" cy="12" r="2"/><circle cx="65" cy="17" r="2"/>
        </>}
      </g>
    </svg>
  );
}

export function SystemLayers(): ReactNode {
  const domains = systemDomains();
  const [domain, setDomain] = useState(0);
  const [level, setLevel] = useState(0);
  const domainTabs = useRef<Array<HTMLButtonElement | null>>([]);
  const uid = useId();
  const {id, choices, detail} = domains[domain]!;
  const levels: {id: LevelId; label: string}[] = [
    {id: 'design', label: translate({id: 'systemModel.layer.design', message: 'Structure'})},
    {id: 'operations', label: translate({id: 'systemModel.layer.operations', message: 'Operations'})},
    {id: 'execution', label: translate({id: 'systemModel.layer.execution', message: 'Execution'})},
  ];
  const edges = [
    translate({id: 'systemModel.edge.design', message: 'Limits available actions'}),
    translate({id: 'systemModel.edge.operations', message: 'Allocates work and resources'}),
  ];

  function handleDomainKey(event: KeyboardEvent<HTMLButtonElement>) {
    const next = event.key === 'ArrowRight' ? (domain + 1) % domains.length
      : event.key === 'ArrowLeft' ? (domain + domains.length - 1) % domains.length
      : event.key === 'Home' ? 0
      : event.key === 'End' ? domains.length - 1
      : undefined;
    if (next === undefined) return;
    event.preventDefault();
    setDomain(next);
    domainTabs.current[next]?.focus();
  }

  return (
    <figure className={styles.scope}>
      <figcaption className={styles.scopeHeader}>
        <span className={styles.scopeLabel}>
          <span className={styles.labelMark} aria-hidden="true" />
          <Translate id="systemModel.schematic">System sketches</Translate>
        </span>
        <span className={styles.scopeMeta}>
          <Translate id="systemModel.illustration">Modeling examples</Translate>
        </span>
      </figcaption>
      <div className={styles.domainTabs} role="tablist" aria-label={translate({id: 'systemModel.domainSelect', message: 'System domains'})}>
        {domains.map((item, index) => (
          <button
            aria-controls={uid + '-panel-' + item.id}
            aria-selected={index === domain}
            className={styles.domainTab}
            id={uid + '-domain-' + item.id}
            key={item.id}
            onClick={() => setDomain(index)}
            onKeyDown={handleDomainKey}
            ref={element => {domainTabs.current[index] = element;}}
            role="tab"
            tabIndex={index === domain ? 0 : -1}
            type="button">
            {item.name}
          </button>
        ))}
      </div>
      {domains.map((item, index) => (
        <div
          className={styles.domainPanel}
          id={uid + '-panel-' + item.id}
          aria-labelledby={uid + '-domain-' + item.id}
          hidden={index !== domain}
          key={item.id}
          role="tabpanel">
          {index === domain && <>
            <ol className={styles.layers} aria-label={translate({id: 'systemModel.layerLabel', message: 'Decision layers'})}>
              {levels.map((item, at) => (
                <li className={styles.layerItem} key={item.id}>
                  <button
                    aria-controls={uid + '-detail'}
                    aria-pressed={at === level}
                    className={styles.layerButton}
                    onClick={() => setLevel(at)}
                    type="button">
                    <span className={styles.levelIndex} aria-hidden="true">0{at + 1}</span>
                    <span className={styles.levelName}>{item.label}</span>
                    <strong className={styles.levelChoice}>{choices[at]}</strong>
                    <LevelGlyph domain={id} level={item.id} />
                  </button>
                  {edges[at] && <span className={styles.layerEdge}>
                    <span aria-hidden="true">↓</span>
                    {edges[at]}
                  </span>}
                </li>
              ))}
            </ol>
            <p className={styles.returnEdge}>
              <span aria-hidden="true">↶</span>
              <Translate id="systemModel.edge.feedback">Execution changes the state for later decisions</Translate>
            </p>
            <p className={styles.levelDetail} id={uid + '-detail'} role="status" aria-atomic="true">{detail[level]}</p>
          </>}
        </div>
      ))}
      <p className={styles.scopeFoot}>
        <Translate id="systemModel.disclaimer">Projects supply the system model and evaluation method.</Translate>
      </p>
    </figure>
  );
}

export function DefinitionModel(): ReactNode {
  return (
    <figure className={styles.definitions}>
      <figcaption className={styles.modelHead}>
        <span className={styles.modelLabel}><Translate id="systemModel.relation.eyebrow">Definition model</Translate></span>
        <span><Translate id="systemModel.relation.caption">The versions behind a measurement</Translate></span>
      </figcaption>
      <div className={styles.inputGroups}>
        <div className={styles.inputGroup}>
          <p className={styles.groupLabel}><Translate id="systemModel.relation.system">The system</Translate></p>
          <div className={styles.modelNode}>
            <strong>Environment Interface</strong>
            <span><Translate id="systemModel.relation.interface">Defines the operations and events the system exposes.</Translate></span>
          </div>
          <p className={styles.modelEdge}><span aria-hidden="true">↑</span> <Translate id="systemModel.relation.implements">Implements</Translate></p>
          <div className={styles.modelNode}>
            <strong>Environment</strong>
            <span><Translate id="systemModel.relation.environment">A specific implementation of the interface.</Translate></span>
          </div>
        </div>
        <div className={styles.inputGroup}>
          <p className={styles.groupLabel}><Translate id="systemModel.relation.decision">The decision</Translate></p>
          <div className={styles.modelNode}>
            <strong>Task</strong>
            <span><Translate id="systemModel.relation.task">Defines decisions and evaluation functions.</Translate></span>
          </div>
          <p className={styles.modelEdge}><span aria-hidden="true">↑</span> <Translate id="systemModel.relation.forTask">Reference the Task version</Translate></p>
          <div className={styles.splitNodes}>
            <div className={styles.modelNode}>
              <strong>Task Instance</strong>
              <span><Translate id="systemModel.relation.instance">Sets the conditions for one case.</Translate></span>
            </div>
            <div className={styles.modelNode}>
              <strong>Candidate</strong>
              <span><Translate id="systemModel.relation.candidate">Supplies values or a decision program.</Translate></span>
            </div>
          </div>
        </div>
      </div>
      <p className={styles.interfaceEdge}><span aria-hidden="true">↖</span> <Translate id="systemModel.relation.usesInterface">The Task references the Environment Interface.</Translate></p>
      <p className={styles.versionEdge}><span aria-hidden="true">↓</span> <Translate id="systemModel.relation.selects">Evaluation selects specific versions</Translate></p>
      <div className={styles.outputGroup}>
        <div className={styles.modelNode}>
          <strong>Evaluation</strong>
          <span><Translate id="systemModel.relation.evaluation">Connects cases, participants, and environments. Sets the procedure, permissions, and trial budget.</Translate></span>
        </div>
        <span className={styles.resultEdge} aria-hidden="true">→</span>
        <div className={styles.modelNode} data-record="">
          <strong><Translate id="systemModel.relation.measurementName">Saved measurement</Translate></strong>
          <span><Translate id="systemModel.relation.measurement">Retains measured results and references to the run that produced them.</Translate></span>
        </div>
      </div>
    </figure>
  );
}
