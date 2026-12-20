import {useId, useRef, useState, type KeyboardEvent} from 'react';
import Translate, {translate} from '@docusaurus/Translate';
import styles from './styles.module.css';

function systemCases() {
  return [
    {
      id: 'transit',
      label: translate({id: 'decisionMap.transit.label', message: 'Transit'}),
      change: translate({id: 'decisionMap.transit.change', message: 'Keep the light green for an approaching bus'}),
      resource: translate({id: 'decisionMap.transit.resource', message: 'Both streets share the same signal cycle.'}),
      outcomes: [
        translate({id: 'decisionMap.transit.bus', message: 'Bus passengers avoid waiting through another red light.'}),
        translate({id: 'decisionMap.transit.cross', message: 'People on the cross street get less time to get through.'}),
      ],
      compare: translate({id: 'decisionMap.transit.compare', message: 'Compare total time spent waiting across both streets, counting everyone on each bus.'}),
    },
    {
      id: 'grid',
      label: translate({id: 'decisionMap.grid.label', message: 'Power grids'}),
      change: translate({id: 'decisionMap.grid.change', message: 'Discharge the battery during the morning peak'}),
      resource: translate({id: 'decisionMap.grid.resource', message: 'Cloudy weather limits how much solar power can recharge it by evening.'}),
      outcomes: [
        translate({id: 'decisionMap.grid.morning', message: 'The site buys less electricity at the morning peak.'}),
        translate({id: 'decisionMap.grid.evening', message: 'Less stored energy is available when demand rises again after sunset.'}),
      ],
      compare: translate({id: 'decisionMap.grid.compare', message: 'Try different discharge times and compare the daily bill and the highest draw from the grid.'}),
    },
    {
      id: 'warehouse',
      label: translate({id: 'decisionMap.warehouse.label', message: 'Warehousing'}),
      change: translate({id: 'decisionMap.warehouse.change', message: 'Give incoming trucks priority at the dock'}),
      resource: translate({id: 'decisionMap.warehouse.resource', message: 'The same crew handles incoming stock and outgoing orders.'}),
      outcomes: [
        translate({id: 'decisionMap.warehouse.inbound', message: 'Pickers get fresh stock sooner.'}),
        translate({id: 'decisionMap.warehouse.outbound', message: 'Packed orders may miss the last truck of the day.'}),
      ],
      compare: translate({id: 'decisionMap.warehouse.compare', message: 'Vary the time reserved for loading and count how many orders ship on time.'}),
    },
    {
      id: 'cloud',
      label: translate({id: 'decisionMap.cloud.label', message: 'Cloud services'}),
      change: translate({id: 'decisionMap.cloud.change', message: 'Start more training jobs at once'}),
      resource: translate({id: 'decisionMap.cloud.resource', message: 'Training jobs and live requests share the same GPUs.'}),
      outcomes: [
        translate({id: 'decisionMap.cloud.training', message: 'Fewer training jobs wait for a free GPU.'}),
        translate({id: 'decisionMap.cloud.requests', message: 'During a traffic spike, users may wait longer for a reply.'}),
      ],
      compare: translate({id: 'decisionMap.cloud.compare', message: 'Try reserving GPUs for live requests and compare response times and training deadlines.'}),
    },
  ] as const;
}

export default function DecisionMap() {
  const [selected, setSelected] = useState(0);
  const tabs = useRef<Array<HTMLButtonElement | null>>([]);
  const id = useId();
  const systems = systemCases();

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
        <strong id={id + '-title'}><Translate id="decisionMap.title">How one decision affects the rest of a system</Translate></strong>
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
          <strong className={styles.change}>{system.change}</strong>
          <p className={styles.resource}>{system.resource}</p>
          <ul className={styles.outcomes}>
            {system.outcomes.map(outcome => <li key={outcome}>{outcome}</li>)}
          </ul>
          <p className={styles.compare}>{system.compare}</p>
        </div>
      ))}
    </figure>
  );
}
