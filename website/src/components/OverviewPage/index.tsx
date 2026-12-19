import type {ReactNode} from 'react';
import Link from '@docusaurus/Link';
import useDocusaurusContext from '@docusaurus/useDocusaurusContext';
import Translate, {translate} from '@docusaurus/Translate';
import {useGettingStartedUrl} from '@site/src/data/homeContent';
import styles from './styles.module.css';

export default function OverviewPage(): ReactNode {
  const gettingStarted = useGettingStartedUrl();
  const {siteConfig} = useDocusaurusContext();
  const reference = String(siteConfig.customFields?.referenceUrl);
  return (
    <div className={styles.page}>
      <header className={styles.intro}>
        <h1><Translate id="overview.title">Designing a comparison in OptPilot</Translate></h1>
        <p className={styles.lede}><Translate id="overview.lead">Suppose a dispatch rule ships more lots after you change a factory model. To isolate the effect of the rule, compare both rules with the same model, initial cases and measurement procedure. OptPilot records which versions went into that comparison.</Translate></p>
      </header>
      <section className={styles.section}>
        <h2><Translate id="overview.design.title">Separate the decision from the simulator</Translate></h2>
        <p><Translate id="overview.design.text">An Environment Interface describes the operations and events a participant can use. A Task says what decisions it can make and how to measure them. A Task Instance sets one case, such as arrivals and starting inventory. Candidates can supply values or implement a decision program for a fixed Task.</Translate></p>
        <p><Translate id="overview.review.text">An Evaluation connects the cases, candidates and environments to a procedure with a trial budget and reporting rules. For example, every dispatch rule can receive the same observation format and legal-action mask while the model advances a separate copy of the same starting case.</Translate></p>
        <Link href={reference + 'definition-contracts/'}><Translate id="overview.contracts.link">Read the definition contracts (English)</Translate> →</Link>
      </section>
      <section className={styles.section}>
        <h2><Translate id="overview.versions.title">Keep earlier runs readable after an edit</Translate></h2>
        <p><Translate id="overview.versions.text">Core saves version references for definitions and captures the files and directory contents they depend on. Saving a revision creates a new version. An existing Evaluation still refers to its original versions. A run history query shows which runs were admitted and sealed. A report query can read a specific saved revision without running the evaluator again.</Translate></p>
        <Link href={reference + 'definition-contracts/#fixed-resources-and-versions'}><Translate id="overview.versions.link">See what a version preserves (English)</Translate> →</Link>
      </section>
      <section className={styles.section}>
        <h2><Translate id="overview.compare.title">Check coverage before choosing the next change</Translate></h2>
        <p><Translate id="overview.compare.text">Start with the planned and completed trials. Then compare measurements within matching cases. In the public three-floor factory study, one rule shipped only five lots in a run even though all five met their deadlines. A 100% on-time rate says little about the work still waiting at the end of the shift.</Translate></p>
        <p><Translate id="overview.generate.text">Use the per-trial evidence to choose a revision. If you use a generator, set its trial budget and specify which metrics it can receive as feedback.</Translate></p>
        <Link href={reference + 'case-study-asteria/'}><Translate id="overview.study.link">Inspect the matched trials (English)</Translate> →</Link>
      </section>
      <nav className={styles.nextSteps} aria-label={translate({id: 'overview.next.label', message: 'OptPilot guides'})}>
        <Link href={gettingStarted}>
          <Translate id="overview.next.start">Run a local comparison</Translate> <b aria-hidden="true">→</b>
        </Link>
        <Link to="/docs/interactive-evaluation">
          <Translate id="overview.next.interactive">Run an interactive Evaluation</Translate> <b aria-hidden="true">→</b>
        </Link>
      </nav>
    </div>
  );
}
