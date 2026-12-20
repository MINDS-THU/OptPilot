import {useId} from 'react';
import {translate} from '@docusaurus/Translate';
import {kinds, type Kind} from './Source';
import styles from './styles.module.css';

// As in Desktop's experiment model, each arrow points from a definition to
// a definition that references it. Each edge has a wide and a narrow route.
type Edge = [from: Kind, to: Kind, wide: string, narrow: string];
const edges: Edge[] = [
  ['EnvironmentInterface', 'Environment', 'M170 110 H180 Q190 110 190 100 V41 Q190 31 200 31 H209', 'M180 66 V75 Q180 83 172 83 H100 Q92 83 92 91 V99'],
  ['EnvironmentInterface', 'Task', 'M170 110 H180 Q190 110 190 120 V179 Q190 189 200 189 H209', 'M180 66 V75 Q180 83 188 83 H260 Q268 83 268 91 V99'],
  ['Task', 'TaskInstance', 'M380 189 H390 Q400 189 400 179 V120 Q400 110 410 110 H419', 'M268 166 V175 Q268 183 260 183 H100 Q92 183 92 191 V199'],
  ['Task', 'Candidate', 'M380 189 H419', 'M268 166 V199'],
  ['Environment', 'Evaluation', 'M380 31 H702 Q715 31 715 44 V78', 'M14 133 H11 Q3 133 3 141 V325 Q3 333 11 333 H101'],
  ['TaskInstance', 'Evaluation', 'M590 110 H629', 'M92 266 V275 Q92 283 100 283 H134 Q142 283 142 291 V299'],
  ['Candidate', 'Evaluation', 'M590 189 H702 Q715 189 715 176 V142', 'M268 266 V275 Q268 283 260 283 H226 Q218 283 218 291 V299'],
];

const symbols = {
  EnvironmentInterface: 'M3 4h6v5H3z M15 15h6v5h-6z M9 6.5h6a4 4 0 0 1 0 8H9a1.5 1.5 0 0 0 0 3h6',
  Environment: 'm12 2 9 5v10l-9 5-9-5V7z M3 7l9 5 9-5 M12 12v10 M7.5 4.5l9 5',
  Task: 'M9 5H5v16h14V5h-4 M9 3h6v4H9z M8 11h8 M8 15h8',
  TaskInstance: 'M14 3H5v18h14V8z M14 3v5h5 M8 12h8 M8 16h5',
  Candidate: 'M9 3C4 3 9 12 3 12c6 0 1 9 6 9 M15 3c5 0 0 9 6 9-6 0-1 9-6 9',
  Evaluation: 'M4 20h16 M6 16v-6 M12 16V4 M18 16V8',
};

function Connections({active, narrow}: {active: Kind; narrow: boolean}) {
  const arrow = useId();
  return (
    <svg className={narrow ? styles.narrow : styles.wide} aria-hidden="true"
      viewBox={narrow ? '0 0 360 366' : '0 0 800 220'} preserveAspectRatio="none">
      <defs>
        <marker id={arrow} viewBox="0 0 8 8" markerWidth="8" markerHeight="8"
          refX="8" refY="4" orient="auto" markerUnits="userSpaceOnUse">
          <path d="M0 0 8 4 0 8Z" fill="currentColor" />
        </marker>
      </defs>
      {edges.map(([from, to, desktop, phone]) => (
        <path key={from + to} data-from={from} data-to={to} data-active={active === from || active === to}
          d={narrow ? phone : desktop} fill="none" stroke="currentColor" vectorEffect="non-scaling-stroke"
          markerEnd={'url(#' + arrow + ')'} />
      ))}
    </svg>
  );
}

type Props = {
  active: Kind;
  onSelect: (kind: Kind) => void;
  nodes: Record<Kind, {name: string; caption: string}>;
};

export function DefinitionMap({active, onSelect, nodes}: Props) {
  return (
    <div className={styles.canvas} role="group"
      aria-label={translate({id: 'core.diagram', message: 'Wafer Fab definition graph'})}>
      <div className={styles.graph}>
        <Connections active={active} narrow={false} />
        <Connections active={active} narrow />
        {kinds.map(kind => (
          <button key={kind} id={'select-' + kind} type="button" data-kind={kind}
            aria-pressed={active === kind} aria-controls="core-definition" onClick={() => onSelect(kind)}>
            <strong>
              <svg viewBox="0 0 24 24" width="19" height="19" fill="none" stroke="currentColor"
                strokeWidth="1.7" strokeLinejoin="round" strokeLinecap="round" aria-hidden="true">
                <path d={symbols[kind]} />
              </svg>
              {nodes[kind].name}
              {(kind === 'Candidate' || kind === 'Evaluation') && <small>×2</small>}
            </strong>
            <span>{nodes[kind].caption}</span>
          </button>
        ))}
      </div>
    </div>
  );
}
