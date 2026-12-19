import type {ReactNode} from 'react';
import useBaseUrl from '@docusaurus/useBaseUrl';
import {translate} from '@docusaurus/Translate';
import Heading from '@theme/Heading';

import styles from './styles.module.css';

function sceneDescriptions() {
  return [
    {
      id: 'wafer-fab',
      name: translate({id: 'scene.fab.name', message: 'Wafer Fab'}),
      alt: translate({id: 'scene.fab.alt', message: 'Wafer fabrication tools and transport lanes in the three-dimensional cleanroom view'}),
      note: translate({id: 'scene.fab.note', message: 'Connect lot dispatch, overhead transport, and batching. Follow how those decisions change queues and tool availability.'}),
    },
    {
      id: 'automated-lab',
      name: translate({id: 'scene.lab.name', message: 'Automated Chemistry Lab'}),
      alt: translate({id: 'scene.lab.alt', message: 'Instrument stations, robot arms and mobile carriers in the three-dimensional laboratory view'}),
      note: translate({id: 'scene.lab.note', message: 'Inspect receiving-station layouts, instrument reservations, and robot handoffs in the same project.'}),
    },
    {
      id: 'asteria-factory',
      name: translate({id: 'scene.asteria.name', message: 'Three-floor Machining & Assembly Plant'}),
      alt: translate({id: 'scene.asteria.alt', message: 'Cutaway of the three-floor plant showing machining and logistics floors'}),
      note: translate({id: 'scene.asteria.note', message: 'Trace jobs and lift traffic across floors. Inspect vehicle movement and the constraints at shared transfer points.'}),
    },
  ] as const;
}

type Scene = ReturnType<typeof sceneDescriptions>[number]['id'];

function SceneImage({src, alt}: {src: string; alt: string}): ReactNode {
  return <img className={styles.image} src={src} alt={alt} width={1600} height={900} loading="lazy" decoding="async" />;
}

export default function SceneShowcase(): ReactNode {
  const media = useBaseUrl('/media/scenes');
  return (
    <ul className={styles.scenes}>
      {sceneDescriptions().map(({id, name, alt, note}, index) => {
        return (
          <li className={styles.scene} key={id}>
            <figure className={styles.figure}>
              <SceneImage src={`${media}/${id}.webp`} alt={alt} />
              <figcaption className={styles.caption}>
                <span className={styles.number} aria-hidden="true">0{index + 1}</span>
                <div>
                  <Heading as="h3">{name}</Heading>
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

export function SceneCase({scene, labelId, children}: {scene: Scene; labelId: string; children: ReactNode}): ReactNode {
  const src = useBaseUrl(`/media/scenes/${scene}.webp`);
  const {alt} = sceneDescriptions().find(description => description.id === scene)!;
  return (
    <section className={styles.case} aria-labelledby={labelId}>
      <a className={styles.imageLink} href={src}>
        <SceneImage src={src} alt={alt} />
      </a>
      <div className={styles.caseText}>{children}</div>
    </section>
  );
}
