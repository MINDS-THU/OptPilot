import {useId, useState, type ReactNode} from 'react';
import useDocusaurusContext from '@docusaurus/useDocusaurusContext';
import Translate, {translate} from '@docusaurus/Translate';

import evidence from '../../../../docs/case-studies/asteria.json';
import styles from './styles.module.css';

const policyLabels: Record<string, () => string> = {
  'Urgency first': () => translate({id: 'dispatch.policy.urgency', message: 'Urgency first'}),
  'Travel first': () => translate({id: 'dispatch.policy.travel', message: 'Travel first'}),
  'Balanced service': () => translate({id: 'dispatch.policy.balanced', message: 'Balanced service'}),
};
type Row = {id: string; shipped: number; onTime: number; wip: number; range?: {min: number; max: number}};
const names: Record<string, string> = evidence.candidateNames;
const repetitions = Array.from(
  new Map(evidence.trials.map(({repetition, seed}) => [repetition, seed])).entries(),
).sort(([a], [b]) => a - b);

export default function DispatchEvidence(): ReactNode {
  const inputId = useId();
  const [repetition, setRepetition] = useState(0);
  const {i18n: {currentLocale}} = useDocusaurusContext();
  const count = new Intl.NumberFormat(currentLocale, {maximumFractionDigits: 1});
  const percent = new Intl.NumberFormat(currentLocale, {style: 'percent', maximumFractionDigits: 1});
  const rows: Row[] = repetition
    ? evidence.trials.filter(trial => trial.repetition === repetition).map(trial => ({
        id: trial.candidateVersionId,
        shipped: trial.metrics.shipped,
        onTime: trial.metrics.on_time_pct,
        wip: trial.metrics.wip,
      }))
    : evidence.aggregates.map(policy => ({
        id: policy.candidateVersionId,
        shipped: policy.metrics.shipped.mean,
        range: policy.metrics.shipped,
        onTime: policy.metrics.on_time_pct.mean,
        wip: policy.metrics.wip.mean,
      }));
  const seed = repetitions.find(([number]) => number === repetition)?.[1];

  return (
    <div className={styles.card}>
      <div className={styles.controls}>
        <label htmlFor={inputId}><Translate id="dispatch.repetition.label">Compare runs</Translate></label>
        <select id={inputId} value={repetition} onChange={event => setRepetition(Number(event.target.value))}>
          <option value={0}>{translate({id: 'dispatch.repetition.all', message: 'All five seeds'})}</option>
          {repetitions.map(([number]) => (
            <option value={number} key={number}>{translate(
              {id: 'dispatch.repetition.option', message: 'Repetition {number}'}, {number: String(number)},
            )}</option>
          ))}
        </select>
      </div>
      <table className={styles.results}>
        <caption className={styles.caption}>
          {seed === undefined
            ? <Translate id="dispatch.caption.mean">Mean across five seeds. The smaller figures show the shipment range.</Translate>
            : <Translate id="dispatch.caption.seed" values={{seed: String(seed)}}>{'Recorded seed {seed}'}</Translate>}
        </caption>
        <thead>
          <tr>
            <th scope="col"><Translate id="dispatch.column.policy">Policy</Translate></th>
            <th scope="col"><Translate id="dispatch.column.shipped">Lots shipped</Translate></th>
            <th scope="col"><Translate id="dispatch.column.onTime">On time</Translate></th>
            <th scope="col"><Translate id="dispatch.column.wip">Ending WIP</Translate></th>
          </tr>
        </thead>
        <tbody>
          {rows.map(row => {
            const name = names[row.id];
            return (
              <tr key={row.id}>
                <th scope="row">{policyLabels[name]?.() ?? name}</th>
                <td>
                  {count.format(row.shipped)}
                  {row.range && <small>{row.range.min}–{row.range.max}</small>}
                </td>
                <td>{percent.format(row.onTime / 100)}</td>
                <td>{count.format(row.wip)}</td>
              </tr>
            );
          })}
        </tbody>
      </table>
      <p className={styles.note}>
        <Translate id="dispatch.note">On time is the share of shipped lots that met their deadline. The summary averages that percentage across five runs. Ending WIP counts work still in process after one hour.</Translate>
      </p>
    </div>
  );
}
