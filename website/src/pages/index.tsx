import type {ReactNode} from 'react';
import useBaseUrl from '@docusaurus/useBaseUrl';
import useBrokenLinks from '@docusaurus/useBrokenLinks';
import Heading from '@theme/Heading';
import Layout from '@theme/Layout';
import Link from '@docusaurus/Link';
import Translate, {translate} from '@docusaurus/Translate';

import ReferenceLink from '@site/src/components/ReferenceLink';
import SceneShowcase from '@site/src/components/SceneShowcase';
import DecisionMap from '@site/src/components/DecisionMap';
import HeroWorkflow from '@site/src/components/HeroWorkflow';
import {DefinitionModel} from '@site/src/components/SystemExplainer';
import styles from './index.module.css';

export default function Home(): ReactNode {
  const method = useBaseUrl('/docs/intro');
  const scenes = useBaseUrl('/docs/scenes');
  const download = useBaseUrl('/docs/demo');
  const start = useBaseUrl('/docs/start');
  const brokenLinks = useBrokenLinks();
  brokenLinks.collectAnchor('cases');
  brokenLinks.collectAnchor('tool-workflow');
  brokenLinks.collectAnchor('definition-model');
  brokenLinks.collectAnchor('example-projects');

  return (
    <Layout
      title={translate({id: 'home.meta.title', message: 'Optimization for complex systems'})}
      description={translate({id: 'home.meta.description', message: 'Define decisions, compare proposed changes, and trace the results. A workbench for agents and teams optimizing complex systems.'})}>
      <main>
        <section className={styles.hero} aria-labelledby="home-title">
          <div className={`${styles.container} ${styles.heroLayout}`}>
            <div className={styles.heroCopy}>
              <h1 id="home-title" className={styles.heroTitle}>
                <Translate id="home.hero.title">Optimize decisions in complex systems</Translate>
              </h1>
              <p className={styles.heroLead}>
                <Translate id="home.hero.lead">A change in design, scheduling or control can shift a constraint elsewhere in the system. OptPilot gives agents explicit decisions to work on and recorded evidence to verify the effects.</Translate>
              </p>
              <div className={styles.heroActions}>
                <Link className="button button--primary button--lg" href={method}>
                  <Translate id="home.hero.method">How OptPilot works</Translate> <span aria-hidden="true">→</span>
                </Link>
                <Link className={styles.inlineLink} href="#cases">
                  <Translate id="home.hero.examples">Explore examples</Translate> <span aria-hidden="true">↓</span>
                </Link>
              </div>
            </div>
            <div className={styles.heroFigure}>
              <DecisionMap />
            </div>
            <p className={styles.heroScope}>
              <Translate id="home.hero.scope">Start with one decision or evaluate several that share a resource or affect one another. Your project supplies the environment and evaluation method.</Translate>
            </p>
          </div>
        </section>

        <section className={styles.modelSection} aria-labelledby="model-title" id="definition-model">
          <div className={`${styles.container} ${styles.modelLayout}`}>
            <div className={styles.sectionCopy}>
              <p className={styles.eyebrow}><Translate id="home.model.label">How it works</Translate></p>
              <Heading as="h2" id="model-title">
                <Translate id="home.model.title">Give agents a decision they can test</Translate>
              </Heading>
              <p>
                <Translate id="home.model.problem">The Environment Interface defines what a decision can observe and change. The Task sets the decision and its evaluation criteria. A Candidate can supply design parameters, an operating rule, or a program that responds during execution.</Translate>
              </p>
              <p>
                  <Translate id="home.model.method">An Evaluation fixes the inputs and procedure. Its saved run links measured outcomes and constraint checks to the exact versions used. A person or an agent can inspect the trade-offs before proposing the next change.</Translate>
              </p>
              <div className={styles.modelLinks}>
                <ReferenceLink className={styles.inlineLink} relativePath="definition-contracts/">
                  <Translate id="home.model.link">Read the definition reference</Translate> <span aria-hidden="true">→</span>
                </ReferenceLink>
              </div>
            </div>
            <DefinitionModel />
          </div>
        </section>

        <section className={styles.evidenceSection} id="cases" aria-labelledby="evidence-title">
          <div className={styles.container}>
            <div className={styles.evidenceLayout}>
              <div className={styles.sectionCopy}>
                <p className={styles.eyebrow}><Translate id="home.evidence.label">Recorded evaluation</Translate></p>
                <Heading as="h2" id="evidence-title">
                  <Translate id="home.evidence.title">How tool design changes a queue</Translate>
                </Heading>
                <p>
                  <Translate id="home.evidence.lead">Two reporting workflows handle the same requests. Their tool boundaries and worker pools determine which calls can overlap. The recorded traces show where each workflow spends time and which deadlines it misses.</Translate>
                </p>
                <p className={styles.evidenceContext}>
                  <Translate id="home.evidence.conditions">The project runs real SQLite queries on synthetic data and models request and service timing.</Translate>
                </p>
                <Link className={styles.inlineLink} href={scenes}>
                  <Translate id="home.evidence.cases">Explore the evaluated projects</Translate> <span aria-hidden="true">→</span>
                </Link>
              </div>
              <div id="tool-workflow" className={styles.evidenceFigure}>
                <HeroWorkflow />
              </div>
            </div>
          </div>
        </section>

        <section className={styles.scenesSection} id="example-projects" aria-labelledby="scene-title">
          <div className={styles.container}>
            <header className={styles.scenesHeading}>
              <div className={styles.sectionCopy}>
                <p className={styles.eyebrow}><Translate id="home.scenes.label">Included in Desktop</Translate></p>
                <Heading as="h2" id="scene-title"><Translate id="home.scenes.title">Example projects</Translate></Heading>
                <p><Translate id="home.scenes.lead">Open each simulation as an editable project. Inspect the task definitions and trace saved evaluations through the results and replay.</Translate></p>
              </div>
              <Link className={styles.inlineLink} href={scenes}>
                <Translate id="home.scenes.link">Browse the project gallery</Translate> <span aria-hidden="true">→</span>
              </Link>
            </header>
            <SceneShowcase />
          </div>
        </section>

        <section className={styles.startSection} aria-labelledby="start-title">
          <div className={`${styles.container} ${styles.startLayout}`}>
            <Heading as="h2" id="start-title"><Translate id="home.start.title">Work with your own system</Translate></Heading>
            <div className={styles.startWay}>
              <p className={styles.eyebrow}>OptPilot Desktop</p>
              <p><Translate id="home.start.desktop">Open or create a project, work with an assistant, and inspect definitions and results in one workspace.</Translate></p>
              <Link className={styles.inlineLink} href={download}>
                <Translate id="home.start.download">Download Desktop</Translate> <span aria-hidden="true">→</span>
              </Link>
            </div>
            <div className={styles.startWay}>
              <p className={styles.eyebrow}>OptPilot Core</p>
              <p><Translate id="home.start.core">Use the CLI or Python to supply an environment and evaluator, or connect the workflows you already use.</Translate></p>
              <Link className={styles.inlineLink} href={start}>
                <Translate id="home.start.guide">Start with Core</Translate> <span aria-hidden="true">→</span>
              </Link>
            </div>
          </div>
        </section>
      </main>
    </Layout>
  );
}
