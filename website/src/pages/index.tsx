import type {ReactNode} from 'react';
import useBaseUrl from '@docusaurus/useBaseUrl';
import useDocusaurusContext from '@docusaurus/useDocusaurusContext';
import Heading from '@theme/Heading';
import Layout from '@theme/Layout';
import Link from '@docusaurus/Link';
import Translate, {translate} from '@docusaurus/Translate';

import DispatchEvidence from '@site/src/components/DispatchEvidence';
import SceneShowcase from '@site/src/components/SceneShowcase';
import {useGettingStartedUrl} from '@site/src/data/homeContent';
import styles from './index.module.css';

export default function Home(): ReactNode {
  const gettingStarted = useGettingStartedUrl();
  const {siteConfig} = useDocusaurusContext();
  const scenes = useBaseUrl('/docs/scenes');
  const download = useBaseUrl('/docs/demo');
  const caseStudy = String(siteConfig.customFields?.referenceUrl) + 'case-study-asteria/';
  const desktopEvidence = String(siteConfig.customFields?.referenceUrl) + 'evidence/#trace-a-desktop-score-to-a-measurement';
  const machining = useBaseUrl('/media/scenes/asteria-machining.webp');
  return (
    <Layout
      title={translate({id: 'homepage.meta.title', message: 'Experiments for iterative optimization'})}
      description={translate({id: 'homepage.meta.description', message: 'Compare candidate solutions on shared cases and use trial evidence to guide the next iteration.'})}>
      <main>
        <section className={styles.hero} aria-labelledby="home-title">
          <div className={`${styles.container} ${styles.heroLayout}`}>
            <div className={styles.heroCopy}>
              <Heading as="h1" id="home-title" className={styles.heroTitle}>
                <Translate id="homepage.hero.title">Compare decisions under fixed conditions</Translate>
              </Heading>
              <p className={styles.heroLead}>
                <Translate id="homepage.hero.lead">Compare policies, programs and parameter settings under fixed conditions. OptPilot records the versions and measurements behind a result. In Desktop, follow a score from its evaluation to the saved decisions and, for recorded simulations, the 3D replay.</Translate>
              </p>
              <div className={styles.heroActions}>
                <Link className="button button--primary" href={gettingStarted}><Translate id="homepage.hero.getStarted">Run your first experiment</Translate> →</Link>
                <Link className={styles.inlineLink} href={download}><Translate id="homepage.hero.download">Download Desktop</Translate> →</Link>
              </div>
            </div>
            <figure className={styles.heroScene}>
              <img src={machining} width={1600} height={900} fetchPriority="high" alt={translate({id: 'scene.asteria.machining.alt', message: 'Enclosed machining centers, roller conveyors and mobile carriers on the machining floor'})} />
              <figcaption>
                <Translate id="homepage.hero.scene">Three-floor Machining &amp; Assembly Plant</Translate>
                <span><Translate id="homepage.scenes.eyebrow">OptPilot Desktop 0.3.0</Translate></span>
              </figcaption>
            </figure>
          </div>
        </section>
        <section className={styles.studySection} aria-labelledby="study-title">
          <div className={`${styles.container} ${styles.heroLayout}`}>
            <header className={styles.studyIntro}>
              <p className={styles.scenesEyebrow}><Translate id="dispatch.study.eyebrow">Case study · Three-floor plant</Translate></p>
              <Heading as="h2" id="study-title"><Translate id="dispatch.study.title">Which dispatch rule handles the same shift better?</Translate></Heading>
              <p><Translate id="dispatch.study.setup">In the public headless model of the three-floor plant, three rules assign mobile vehicles to jobs. Each sees the same type of observation and legal-action mask. The study runs each rule for one simulated hour on each of five matched seeds.</Translate></p>
              <p><Translate id="dispatch.study.finding">Travel first shipped the most on average, but fell from 33 lots in one run to 5 in another. It still met every shipped lot’s deadline in the five-lot run. Select repetition 4 to see why you need both metrics.</Translate></p>
              <Link className={styles.inlineLink} href={caseStudy}><Translate id="dispatch.study.link">Reproduce the study and inspect the evidence</Translate> →</Link>
            </header>
            <DispatchEvidence />
          </div>
        </section>
        <section className={styles.scenesSection} aria-labelledby="scene-title">
          <div className={styles.container}>
            <header className={styles.scenesHeading}>
              <div>
                <p className={styles.scenesEyebrow}><Translate id="homepage.scenes.eyebrow">OptPilot Desktop 0.3.0</Translate></p>
                <Heading as="h2" id="scene-title"><Translate id="homepage.scenes.title">Three simulation scenes</Translate></Heading>
              </div>
              <Link className={styles.inlineLink} href={scenes}><Translate id="homepage.scenes.link">Explore the scenes</Translate> →</Link>
            </header>
            <SceneShowcase />
          </div>
        </section>
        <section className={styles.measurementSection} aria-labelledby="measurement-title">
          <div className={`${styles.container} ${styles.heroLayout}`}>
            <header className={styles.studyIntro}>
              <p className={styles.scenesEyebrow}><Translate id="homepage.measurement.eyebrow">Saved evaluation · Desktop 0.3.0</Translate></p>
              <Heading as="h2" id="measurement-title"><Translate id="homepage.measurement.title">From a score to the decisions that produced it</Translate></Heading>
              <p><Translate id="homepage.measurement.setup">Two controllers start from the same factory state. Each makes decisions about dispatch and lift scheduling over a one-hour shift. The report links each score to its measurement. The 3D replay opens the model frames captured in that measurement.</Translate></p>
              <Link className={styles.inlineLink} href={desktopEvidence}><Translate id="homepage.measurement.link">Follow one recorded evaluation</Translate> →</Link>
            </header>
            <figure className={styles.measurement}>
              <table>
                <caption><Translate id="homepage.measurement.caption">Same task instance, Environment v1 and seed 42</Translate></caption>
                <thead>
                  <tr>
                    <th scope="col"><Translate id="dispatch.column.policy">Policy</Translate></th>
                    <th scope="col"><Translate id="dispatch.column.shipped">Lots shipped</Translate></th>
                    <th scope="col"><Translate id="homepage.measurement.ontime">On-time lots</Translate></th>
                    <th scope="col"><Translate id="homepage.measurement.late">Late lots</Translate></th>
                  </tr>
                </thead>
                <tbody>
                  <tr><th scope="row"><Translate id="homepage.measurement.balanced">Balanced dispatch</Translate></th><td>22</td><td>16</td><td>6</td></tr>
                  <tr><th scope="row"><Translate id="homepage.measurement.urgency">Urgency-first dispatch</Translate></th><td>21</td><td>11</td><td>10</td></tr>
                </tbody>
              </table>
              <figcaption><Translate id="homepage.measurement.note">Lift scheduling also changes, from balanced to oldest first. Each measurement records six dispatch and six lift decisions. This Desktop simulation is separate from the public study above.</Translate></figcaption>
            </figure>
          </div>
        </section>
      </main>
    </Layout>
  );
}
