import type {ReactNode} from 'react';
import useBaseUrl from '@docusaurus/useBaseUrl';
import useBrokenLinks from '@docusaurus/useBrokenLinks';
import Heading from '@theme/Heading';
import Layout from '@theme/Layout';
import Link from '@docusaurus/Link';
import Translate, {translate} from '@docusaurus/Translate';

import ReferenceLink from '@site/src/components/ReferenceLink';
import SceneShowcase, {DemoVideo} from '@site/src/components/SceneShowcase';
import DecisionMap from '@site/src/components/DecisionMap';
import {DefinitionModel} from '@site/src/components/SystemExplainer';
import styles from './index.module.css';

export default function Home(): ReactNode {
  const method = useBaseUrl('/docs/intro');
  const scenes = useBaseUrl('/docs/scenes');
  const download = useBaseUrl('/docs/demo');
  const start = useBaseUrl('/docs/start#run-a-comparison-with-core');
  const brokenLinks = useBrokenLinks();
  brokenLinks.collectAnchor('walkthrough');
  brokenLinks.collectAnchor('definition-model');
  brokenLinks.collectAnchor('example-projects');

  return (
    <Layout
      title={translate({id: 'home.meta.title', message: 'Optimize decisions in complex systems'})}
      description={translate({id: 'home.meta.description', message: 'Use OptPilot to test changes in a model of your system. Compare the effects on queues, costs and delivery times under the same conditions.'})}>
      <main>
        <section className={styles.hero} aria-labelledby="home-title">
          <div className={`${styles.container} ${styles.heroLayout}`}>
            <div className={styles.heroCopy}>
              <h1 id="home-title" className={styles.heroTitle}>
                <Translate id="home.hero.title">Optimize decisions in complex systems</Translate>
              </h1>
              <p className={styles.heroLead}>
                <Translate id="home.hero.lead">City traffic, power grids and cloud services all depend on decisions that interact. In a complex system, one choice can change what is possible elsewhere or later on.</Translate>
              </p>
              <p className={styles.heroScope}>
                <Translate id="home.hero.scope">Test alternatives in OptPilot and see how each one affects the system as a whole.</Translate>
              </p>
              <div className={styles.heroActions}>
                <Link className="button button--primary button--lg" href="#walkthrough">
                  <Translate id="home.hero.walkthrough">Watch the full walkthrough</Translate> <span aria-hidden="true">↓</span>
                </Link>
                <Link className={styles.inlineLink} href="#example-projects">
                  <Translate id="home.hero.examples">Explore examples</Translate> <span aria-hidden="true">↓</span>
                </Link>
              </div>
            </div>
            <div className={styles.heroFigure}>
              <DecisionMap />
            </div>
          </div>
        </section>

        <section className={styles.scenesSection} id="example-projects" aria-labelledby="scene-title">
          <div className={styles.container}>
            <header className={styles.scenesHeading}>
              <div className={styles.sectionCopy}>
                <p className={styles.eyebrow}><Translate id="home.scenes.label">Desktop demos</Translate></p>
                <Heading as="h2" id="scene-title"><Translate id="home.scenes.title">Example projects</Translate></Heading>
                <p><Translate id="home.scenes.lead">Follow a wafer lot, a sample or an order through the system. Replay two runs side by side to see where their paths diverge.</Translate></p>
              </div>
              <Link className={styles.inlineLink} href={scenes}>
                <Translate id="home.scenes.link">Browse the project gallery</Translate> <span aria-hidden="true">→</span>
              </Link>
            </header>
            <SceneShowcase />
          </div>
        </section>

        <section className={styles.modelSection} aria-labelledby="model-title" id="definition-model">
          <div className={`${styles.container} ${styles.modelLayout}`}>
            <div className={styles.sectionCopy}>
              <p className={styles.eyebrow}><Translate id="home.model.label">What OptPilot does</Translate></p>
              <Heading as="h2" id="model-title">
                <Translate id="home.model.title">Test several decisions in one model</Translate>
              </Heading>
              <p>
                <Translate id="home.model.problem">In a wafer fab, you can test which machine should take the next lot, which vehicle should pick it up and how long a furnace should wait for a second lot. Each task uses the same factory model.</Translate>
              </p>
              <p>
                  <Translate id="home.model.method">Give your agent a goal and the constraints it must respect. Run the proposed changes against the same production plan. OptPilot saves the versions and results together so you can trace a delay back to the run that produced it.</Translate>
              </p>
              <div className={styles.modelLinks}>
                <Link className={styles.inlineLink} href={method}>
                  <Translate id="home.hero.method">How OptPilot works</Translate> <span aria-hidden="true">→</span>
                </Link>
                <ReferenceLink className={styles.inlineLink} relativePath="definition-contracts/">
                  <Translate id="home.model.link">Read the definition reference</Translate> <span aria-hidden="true">→</span>
                </ReferenceLink>
              </div>
            </div>
            <DefinitionModel />
          </div>
        </section>

        <section className={styles.walkthrough} id="walkthrough" aria-labelledby="walkthrough-title">
          <div className={styles.container}>
            <header className={styles.walkthroughHeading}>
              <div className={styles.sectionCopy}>
                <p className={styles.eyebrow}><Translate id="home.walkthrough.label">Full walkthrough</Translate></p>
                <Heading as="h2" id="walkthrough-title">
                  <Translate id="home.walkthrough.title">From a working model to a shared project</Translate>
                </Heading>
              </div>
              <p>
                <Translate id="home.walkthrough.steps">Connect an agent, register a SimCraft model and test two dispatch rules. See how the same workflow applies to lab equipment and factory lifts, then export the project.</Translate>
              </p>
            </header>
            <figure className={styles.recording}>
              <DemoVideo id="walkthrough" name={translate({id: 'home.walkthrough.video', message: 'OptPilot walkthrough with three example projects'})} />
              <figcaption><Translate id="home.walkthrough.note">A scripted local agent runs the fab comparison. The other two projects use saved experiments.</Translate></figcaption>
            </figure>
          </div>
        </section>

        <section className={styles.startSection} aria-labelledby="start-title">
          <div className={`${styles.container} ${styles.startLayout}`}>
            <Heading as="h2" id="start-title"><Translate id="home.start.title">Work with your own system</Translate></Heading>
            <div className={styles.startWay}>
              <p className={styles.eyebrow}>OptPilot Desktop</p>
              <p><Translate id="home.start.desktop">Start from a simulator you already use. Your agent can adapt the code in an existing repository to run experiments in OptPilot.</Translate></p>
              <Link className={styles.inlineLink} href={download}>
                <Translate id="home.start.download">Download Desktop</Translate> <span aria-hidden="true">→</span>
              </Link>
            </div>
            <div className={styles.startWay}>
              <p className={styles.eyebrow}>OptPilot Core</p>
              <p><Translate id="home.start.core">Use Python or the command line to define tasks, run evaluations and work with saved results.</Translate></p>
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
