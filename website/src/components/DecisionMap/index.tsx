import {translate} from '@docusaurus/Translate';
import IndustrySketch from './IndustrySketch';
import styles from './styles.module.css';
import ModelSystem from './ModelSystem';
import AgentArchitecture from './AgentArchitecture';
import DiscoveryCycle from './DiscoveryCycle';

function systems() {
  return [
    {
      image: 'models',
      Diagram: ModelSystem,
      name: translate({id: 'systems.models', message: 'LLM training and inference'}),
      tasks: translate({id: 'systems.models.tasks', message: 'Allocate GPUs across training and inference. Choose model size, training data mix, token budget and parallelism. Evaluate checkpoints, deploy a model and scale its replicas. Route requests and schedule prefill and decoding within memory and latency limits.'}),
    },
    {
      image: 'agents',
      Diagram: AgentArchitecture,
      name: translate({id: 'systems.agents', message: 'Agentic AI systems'}),
      tasks: translate({id: 'systems.agents.tasks', message: 'Design the agent loop and how agents share state and combine results. Decide which agent processes run in parallel and allocate time, tokens and compute. Log raw outputs from models and tools, then select excerpts or summaries from the full record for each context window. Improve Agent Skills, tool interfaces and memory retrieval.'}),
    },
    {
      image: 'discovery',
      Diagram: DiscoveryCycle,
      name: translate({id: 'systems.discovery', message: 'Automated scientific discovery'}),
      tasks: translate({id: 'systems.discovery.tasks', message: 'Choose hypotheses to test or properties to optimize. Set controls and quality criteria. Plan when to branch or repeat a test, schedule shared instruments and verify sample transfers. Use measurements to update the model and choose the next set of experimental conditions.'}),
    },
    {
      image: 'power',
      name: translate({id: 'systems.power', message: 'Power systems'}),
      tasks: translate({id: 'systems.power.tasks', message: 'Site power plants and storage, plan grid upgrades and schedule maintenance. Choose which generators to run and how much reserve to keep. Balance output, battery use and flexible demand.'}),
    },
    {
      image: 'care',
      name: translate({id: 'systems.care', message: 'Hospital operations'}),
      tasks: translate({id: 'systems.care.tasks', message: 'Allocate beds and equipment across departments. Coordinate staffing, appointments, surgery and recovery beds. Balance planned admissions with emergency demand and coordinate transfers and discharge.'}),
    },
    {
      image: 'transit',
      name: translate({id: 'systems.transit', message: 'Urban rail'}),
      tasks: translate({id: 'systems.transit.tasks', message: 'Plan lines and interchanges. Set service patterns and headways to match demand. Coordinate timetables, trains, crews and maintenance. Add service for demand surges and adjust schedules during disruptions.'}),
    },
    {
      image: 'supply',
      name: translate({id: 'systems.supply', message: 'Supply chains'}),
      tasks: translate({id: 'systems.supply.tasks', message: 'Locate plants and warehouses. Select suppliers and plan production. Set safety stock and replenishment rules based on demand and lead times. Assign orders to warehouses, route deliveries and manage returns.'}),
    },
  ] as const;
}

export default function DecisionMap() {
  return (
    <figure className={styles.landscape} aria-label={translate({id: 'systems.title', message: 'Decision tasks in complex systems'})}>
      <svg width="0" height="0" aria-hidden="true" focusable="false" className={styles.palette}>
        <defs>
          {/* The detail drawings have opaque white paper. Keep graphite strokes
              neutral and map saturated marks to lavender, preserving shading. */}
          <filter id="optpilot-sketch-palette" colorInterpolationFilters="sRGB">
            <feColorMatrix type="matrix" values="
               0.17  1.11 -0.28 0 0
               0.38  0.77 -0.15 0 0
              -0.08  1.53 -0.45 0 0
               0     0     0    1 0" />
          </filter>
          <filter id="optpilot-sketch-palette-dark" colorInterpolationFilters="sRGB">
            <feColorMatrix type="matrix" values="
              -0.46 -0.05 -0.49 0 1
              -0.25 -0.45 -0.30 0 1
              -0.77  0.46 -0.69 0 1
               0     0     0    1 0" />
          </filter>
          {/* The transparent scenes use two inks. Their green channel separates
              the linework from the broad blue washes replaced in IndustrySketch. */}
          <filter id="optpilot-linework" colorInterpolationFilters="sRGB">
            <feComponentTransfer>
              <feFuncG type="table" tableValues="0 0 0 .19 .34 .34 .34 .34 .34" />
            </feComponentTransfer>
            <feColorMatrix type="matrix" values="
              0  0 0 0 .19
              0  0 0 0 .18
              0  0 0 0 .205
              0 -1 0 1 0" />
          </filter>
        </defs>
      </svg>
      <ul className={styles.examples}>
        {systems().map(item => (
          <li key={item.image} className={'Diagram' in item ? styles.system : styles.industry}>
            <span className={styles.drawing}>
              {'Diagram' in item ? <item.Diagram /> : <IndustrySketch name={item.image} />}
            </span>
            <div className={styles.caption}>
              <strong>{item.name}</strong>
              <p>{item.tasks}</p>
            </div>
          </li>
        ))}
      </ul>
    </figure>
  );
}
