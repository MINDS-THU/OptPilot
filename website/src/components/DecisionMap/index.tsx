import {useId, useRef, useState, type KeyboardEvent} from 'react';
import Translate, {translate} from '@docusaurus/Translate';
import styles from './styles.module.css';

const symbols = {
  agent: ['M7 16h9m8-5h11m-11 10h11m6-10 8 5-8 5M16 16l8-5m-8 5 8 5',
    'M9 10h9v12H9zm13 0h9v12h-9zm13 0h9v12h-9m14-6h10m-3-3 3 3-3 3',
    'M11 16h32m-4-4 4 4-4 4m13-9a7 7 0 1 1-3 10m0-10h3V8'],
  lab: ['M7 23h50M12 19h11l3-9h9l3 9h12m-27 4v-4m15 4v-4m-10-4h5',
    'M9 10h47v14H9zm9 0v14m9-14v14m9-14v14m9-14v14m-25-7h14m13 0h6',
    'M11 24h9m-4 0v-5l11-8 11 5m-3 3 3-3 2-4m7 11h10m-9-5h6v5'],
  grid: ['M8 16h48M20 16v9m12-9v-9m12 9v9m-26 0h4m8-18h4m8 18h4',
    'M9 23h47m-44-2v-7h12v7m4 0V7h12v14m4 0V11h9v10',
    'M9 16c5-14 11-14 16 0s11 14 16 0 11-14 16 0M9 16h48'],
  network: ['M9 16 24 7l16 18 15-9M9 16l15 9L40 7l15 9M24 7h16M24 25h16',
    'M9 16h15l14-8h16m-30 8 14 8h16m-4-20 4 4-4 4',
    'M9 23h46M11 19l9-1 8-7 8 1 8 5 9-5M9 8h46'],
} as const;

function systemCases() {
  return [
    {
      id: 'agent',
      label: translate({id: 'decisionMap.agent.label', message: 'Agent workflows'}),
      decisions: [
        {
          name: translate({id: 'decisionMap.agent.design', message: 'Tool boundaries'}),
          detail: translate({id: 'decisionMap.agent.designEffect', message: 'Tool composition determines which calls can use separate worker pools.'}),
        },
        {
          name: translate({id: 'decisionMap.agent.operations', message: 'Request admission'}),
          detail: translate({id: 'decisionMap.agent.operationsEffect', message: 'Admission determines which calls run and what capacity remains for retries.'}),
        },
        {
          name: translate({id: 'decisionMap.agent.execution', message: 'Retry policy'}),
          detail: translate({id: 'decisionMap.agent.executionEffect', message: 'Retries can recover failed calls and delay requests in the queue.'}),
        },
      ],
      effects: translate({id: 'decisionMap.agent.effects', message: 'Queue length, deadlines and result correctness'}),
    },
    {
      id: 'lab',
      label: translate({id: 'decisionMap.lab.label', message: 'Chemistry lab'}),
      decisions: [
        {
          name: translate({id: 'decisionMap.lab.design', message: 'Fixture placement'}),
          detail: translate({id: 'decisionMap.lab.designEffect', message: 'A new receiving position can require trials before work resumes.'}),
        },
        {
          name: translate({id: 'decisionMap.lab.operations', message: 'Equipment reservations'}),
          detail: translate({id: 'decisionMap.lab.operationsEffect', message: 'Trial time on shared equipment limits which paths can be tested.'}),
        },
        {
          name: translate({id: 'decisionMap.lab.execution', message: 'Manipulator trajectory'}),
          detail: translate({id: 'decisionMap.lab.executionEffect', message: 'The chosen approach affects clearance and whether the handoff qualifies.'}),
        },
      ],
      effects: translate({id: 'decisionMap.lab.effects', message: 'Commissioning time, equipment use and qualification'}),
    },
    {
      id: 'grid',
      label: translate({id: 'decisionMap.grid.label', message: 'Power grids'}),
      decisions: [
        {
          name: translate({id: 'decisionMap.grid.design', message: 'Feeder and storage layout'}),
          detail: translate({id: 'decisionMap.grid.designEffect', message: 'Network layout and storage placement determine where capacity is available.'}),
        },
        {
          name: translate({id: 'decisionMap.grid.operations', message: 'Dispatch and reserves'}),
          detail: translate({id: 'decisionMap.grid.operationsEffect', message: 'Dispatch determines which inverters have capacity for local voltage control.'}),
        },
        {
          name: translate({id: 'decisionMap.grid.execution', message: 'Local voltage control'}),
          detail: translate({id: 'decisionMap.grid.executionEffect', message: 'Inverter settings affect voltage and the capacity remaining for other responses.'}),
        },
      ],
      effects: translate({id: 'decisionMap.grid.effects', message: 'Voltage limits, operating cost and reserve coverage'}),
    },
    {
      id: 'network',
      label: translate({id: 'decisionMap.network.label', message: 'Communications'}),
      decisions: [
        {
          name: translate({id: 'decisionMap.network.design', message: 'Link and edge capacity'}),
          detail: translate({id: 'decisionMap.network.designEffect', message: 'Capacity and service placement determine which paths can carry traffic.'}),
        },
        {
          name: translate({id: 'decisionMap.network.operations', message: 'Routing and admission'}),
          detail: translate({id: 'decisionMap.network.operationsEffect', message: 'Flows sharing a path can build queues that trigger congestion control.'}),
        },
        {
          name: translate({id: 'decisionMap.network.execution', message: 'Congestion control'}),
          detail: translate({id: 'decisionMap.network.executionEffect', message: 'Changes in sending rates affect delay, loss and throughput for other flows.'}),
        },
      ],
      effects: translate({id: 'decisionMap.network.effects', message: 'Delay, loss and how bandwidth is shared'}),
    },
  ] as const;
}

export default function DecisionMap() {
  const [selected, setSelected] = useState(0);
  const tabs = useRef<Array<HTMLButtonElement | null>>([]);
  const id = useId();
  const systems = systemCases();
  const layers = [
    translate({id: 'decisionMap.design', message: 'System design'}),
    translate({id: 'decisionMap.operations', message: 'Scheduling'}),
    translate({id: 'decisionMap.execution', message: 'Control and execution'}),
  ];

  function onTabKey(event: KeyboardEvent<HTMLButtonElement>) {
    let index = selected;
    switch (event.key) {
      case 'Home': index = 0; break;
      case 'End': index = systems.length - 1; break;
      case 'ArrowLeft': index = (selected - 1 + systems.length) % systems.length; break;
      case 'ArrowRight': index = (selected + 1) % systems.length; break;
      default: return;
    }
    event.preventDefault();
    setSelected(index);
    tabs.current[index]?.focus();
  }

  return (
    <figure className={styles.figure} aria-labelledby={id + '-title'}>
      <figcaption className={styles.caption}>
        <strong id={id + '-title'}><Translate id="decisionMap.title">How decisions interact</Translate></strong>
        <span><Translate id="decisionMap.kicker">Modeling examples</Translate></span>
      </figcaption>
      <div className={styles.tabs} role="tablist"
        aria-label={translate({id: 'decisionMap.system', message: 'Example systems'})}>
        {systems.map((system, index) => (
          <button key={system.id} ref={button => {tabs.current[index] = button;}}
            className={styles.tab} type="button" role="tab"
            id={id + '-tab-' + system.id} aria-controls={id + '-panel-' + system.id}
            aria-selected={selected === index} tabIndex={selected === index ? 0 : -1}
            onClick={() => setSelected(index)} onKeyDown={onTabKey}>
            {system.label}
          </button>
        ))}
      </div>
      {systems.map((system, index) => (
        <div key={system.id} className={styles.panel} id={id + '-panel-' + system.id}
          role="tabpanel" tabIndex={0} aria-labelledby={id + '-tab-' + system.id} hidden={selected !== index}>
          <div className={styles.flow}>
            <ol className={styles.decisions} role="list">
              {system.decisions.map((decision, layer) => (
                <li key={layer} className={styles.row}>
                  <div className={styles.decision}>
                    <span className={styles.layer}>{layers[layer]}</span>
                    <strong className={styles.name}>{decision.name}</strong>
                    <svg className={styles.symbol} viewBox="0 0 64 32" fill="none" aria-hidden="true">
                      <path d={symbols[system.id][layer]} stroke="currentColor" strokeWidth="1.45" strokeLinecap="round" strokeLinejoin="round" />
                    </svg>
                  </div>
                  <p>{decision.detail}</p>
                </li>
              ))}
            </ol>
            <div className={styles.feedback}>
              <div>
                <strong><Translate id="decisionMap.feedback">What to observe</Translate></strong>
                <span>{system.effects}</span>
              </div>
              <span className={styles.revision}><Translate id="decisionMap.revision">Guide the next change</Translate></span>
            </div>
            <span className={styles.loop} aria-hidden="true" />
          </div>
        </div>
      ))}
    </figure>
  );
}
