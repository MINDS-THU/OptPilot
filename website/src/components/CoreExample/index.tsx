import {useRef, useState} from 'react';
import Link from '@docusaurus/Link';
import Heading from '@theme/Heading';
import Translate from '@docusaurus/Translate';
import {definitions} from './definitions';
import useBaseUrl from '@docusaurus/useBaseUrl';
import FabTaskMap from './FabTaskMap';
import {DefinitionMap} from './DefinitionMap';
import FullSource, {DefinitionCode, FirstSteps, type Kind} from './Source';
import styles from './styles.module.css';

function Definitions() {
  const [active, setActive] = useState<Kind>('EnvironmentInterface');
  const details = useRef<HTMLDivElement>(null);
  function select(kind: Kind) {
    setActive(kind);
    // Reveal the explanation if the graph is near the bottom of the viewport.
    const top = details.current?.getBoundingClientRect().top;
    const limit = Math.min(window.innerHeight * .61, window.innerHeight - 240);
    if (top != null && (top > limit || top < 70)) {
      window.scrollBy({
        top: top - (top < 70 ? 90 : Math.max(100, limit)),
        // A second node click can interrupt a pending smooth scroll.
        behavior: 'instant',
      });
    }
  }

  const nodes = definitions();
  const current = nodes[active];
  const first = active === 'EnvironmentInterface';

  return (
    <>
      <div className={styles.heading} id="fab-example">
        <h3><Translate id="core.define">Which vehicle should pick up the next carrier during maintenance?</Translate></h3>
        <p><Translate id="core.hint">Select an object to see its role and the Python example.</Translate></p>
      </div>
      <p className={styles.structure}>
        <Translate id="core.structure">In the simulated fab, overhead vehicles move wafer carriers between tools and stockers. We use six OptPilot objects to define this comparison. Both policies use the same 20 vehicles, 360 lots and nearest available stocker rule. When several vehicles are free, one policy sends the longest-idle vehicle and the other sends the one expected to reach pickup first.</Translate>
      </p>
      <DefinitionMap active={active} nodes={nodes} onSelect={select} />
      <div ref={details} className={styles.detail} id="core-definition" role="region" aria-labelledby={'select-' + active}>
        <div className={styles.description} aria-live="polite" aria-atomic="true">
          <h3>{current.name}</h3>
          {current.name !== active && <code>{active}</code>}
          <p>{current.definition}</p>
          <p>{current.usage}</p>
          <h4 className={styles.exampleHeading}>
            <Translate id="core.fabExample">In the wafer fab</Translate>
          </h4>
          <dl className={styles.facts}>
            {current.example.map(({label, text}) => (
              <div key={label}><dt>{label}</dt><dd>{text}</dd></div>
            ))}
          </dl>
        </div>
        <div className={styles.snippet} id={'code-' + active} key={active}>
          <div className={styles.path}>
            <span>{first ? 'first_steps.py' : 'define.py'} <span aria-hidden="true">/</span> {active}</span>
            <span className={styles.excerpt}>
              {first ? <Translate id="core.example">Runnable example</Translate> : <Translate id="core.excerpt">Python excerpt</Translate>}
            </span>
          </div>
          {first ? <FirstSteps /> : <DefinitionCode kind={active} />}
          <p className={styles.codeNote}>{current.codeNote}</p>
        </div>
      </div>
    </>
  );
}

export default function CoreExample() {
  const guide = useBaseUrl('/docs/start#run-a-comparison-with-core');
  return (
    <section id="core" aria-labelledby="core-title">
      <div className={styles.container}>
        <header className={styles.introduction}>
          <p className={styles.kicker}>OptPilot Core</p>
          <Heading as="h2" id="core-title"><Translate id="core.title">Break complex optimization problems into well-defined tasks</Translate></Heading>
          <p className={styles.lead}>
            <Translate id="core.intro">OptPilot Core lets you study decisions at different levels of a system, individually or together. Environment interfaces describe the operations a system offers. Tasks define what a candidate can observe and decide, and how to score the outcome. With these definitions, agents can help develop candidates and manage experiments.</Translate>
          </p>
        </header>
        <FabTaskMap />
        <Definitions />
        <div className={styles.actions}>
          <FullSource />
          <Link href={guide}><Translate id="core.guide">Run the full example</Translate> <span aria-hidden="true">→</span></Link>
        </div>
      </div>
    </section>
  );
}
