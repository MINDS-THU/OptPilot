import type {ReactNode} from 'react';
import useBaseUrl from '@docusaurus/useBaseUrl';
import {translate} from '@docusaurus/Translate';
import Heading from '@theme/Heading';

import styles from './styles.module.css';

export default function SceneShowcase({fullSize = false, headingLevel = 'h3'}: {
  fullSize?: boolean;
  headingLevel?: 'h2' | 'h3';
}): ReactNode {
  const media = useBaseUrl('/media/scenes');
  const scenes = [
    {
      id: 'wafer-fab',
      name: translate({id: 'scene.fab.name', message: 'Wafer Fab'}),
      alt: translate({id: 'scene.fab.alt', message: 'Wafer fabrication tools and transport lanes in the three-dimensional cleanroom view'}),
      note: translate({id: 'scene.fab.note', message: 'Dispatch wafer lots across lithography tools. Follow the queue, changeovers and on-time completions.'}),
    },
    {
      id: 'automated-lab',
      name: translate({id: 'scene.lab.name', message: 'Automated Chemistry Lab'}),
      alt: translate({id: 'scene.lab.alt', message: 'Instrument stations, robot arms and mobile carriers in the three-dimensional laboratory view'}),
      note: translate({id: 'scene.lab.note', message: 'Schedule instruments and sample transfers. Follow the handoffs and check when readouts are ready.'}),
    },
    {
      id: 'asteria-factory',
      name: translate({id: 'scene.asteria.name', message: 'Three-floor Machining & Assembly Plant'}),
      alt: translate({id: 'scene.asteria.alt', message: 'Three-dimensional cutaway of the Asteria factory showing its machining and logistics floors'}),
      note: translate({id: 'scene.asteria.note', message: 'Route vehicles and jobs through a multilevel factory. Follow production, lift traffic and shipments.'}),
    },
  ];
  return (
    <ul className={styles.scenes}>
      {scenes.map(({id, name, alt, note}, index) => {
        const src = `${media}/${id}.webp`;
        const image = (
          <img className={styles.image} src={src} alt={alt} width={1600} height={900} loading="lazy" decoding="async" />
        );
        return (
          <li className={styles.scene} key={id}>
            <figure className={styles.figure}>
              {fullSize ? <a className={styles.imageLink} href={src}>{image}</a> : image}
              <figcaption className={styles.caption}>
                <span className={styles.number} aria-hidden="true">0{index + 1}</span>
                <div>
                  <Heading as={headingLevel}>{name}</Heading>
                  <p>{note}</p>
                </div>
              </figcaption>
            </figure>
          </li>
        );
      })}
    </ul>
  );
}

export function AsteriaMachining(): ReactNode {
  const src = useBaseUrl('/media/scenes/asteria-machining.webp');
  const alt = translate({id: 'scene.asteria.machining.alt', message: 'Enclosed machining centers, roller conveyors and mobile carriers on the Asteria manufacturing floor'});
  return (
    <figure className={styles.machining}>
      <a className={styles.imageLink} href={src}>
        <img className={styles.image} src={src} alt={alt} width={1600} height={900} loading="lazy" decoding="async" />
      </a>
    </figure>
  );
}
