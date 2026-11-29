import type {ReactNode} from 'react';
import Link from '@docusaurus/Link';
import Translate, {translate} from '@docusaurus/Translate';
import {useGettingStartedUrl} from '@site/src/data/homeContent';
import styles from './styles.module.css';

export default function OverviewPage(): ReactNode {
  const gettingStarted = useGettingStartedUrl();
  return (
    <div className={styles.page}>
      <header className={styles.intro}>
        <h1><Translate id="overview.title">Designing a comparison in OptPilot</Translate></h1>
        <p className={styles.lede}><Translate id="overview.lead">A score can change when you change the solution, the cases or the evaluator. To measure the effect of a revision, compare both versions on the same cases with the same evaluator.</Translate></p>
      </header>
      <section className={styles.section}>
        <h2><Translate id="overview.design.title">Define the scenario and the decision</Translate></h2>
        <p><Translate id="overview.design.text">The task defines what a candidate receives, what it returns and how the evaluator measures performance. An environment can supply a simulator or shared settings. Each task instance specifies one case, and a suite groups instances into a shared test set.</Translate></p>
        <p><Translate id="overview.review.text">A study selects the candidates and cases to run, the metric and the number of repetitions. Reviewing it saves the exact versions and settings for that comparison.</Translate></p>
      </section>
      <section className={styles.section}>
        <h2><Translate id="overview.compare.title">Decide what to try next</Translate></h2>
        <p><Translate id="overview.compare.text">Open a trial to see which candidate ran, how it scored and what evidence the evaluator returned. Check the coverage and any failed trials when reading averages.</Translate></p>
        <p><Translate id="overview.generate.text">Save a revision as a new candidate. To automate proposals, give a generator a budget and specify which metrics the task can return as feedback.</Translate></p>
      </section>
      <nav className={styles.nextSteps} aria-label={translate({id: 'overview.next.label', message: 'OptPilot guides'})}>
        <Link href={gettingStarted}>
          <Translate id="overview.next.start">Run a local comparison</Translate> <b aria-hidden="true">→</b>
        </Link>
      </nav>
    </div>
  );
}
