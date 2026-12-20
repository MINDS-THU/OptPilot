import {useRef, useState} from 'react';
import Link from '@docusaurus/Link';
import Translate, {translate} from '@docusaurus/Translate';
import {fabOperations} from './FabOperations';
import s from './fab.module.css';

type Operation = keyof ReturnType<typeof fabOperations>;
type Task = {
  id: string;
  name: string;
  controls: Operation[];
  explanation: string;
  objectives: string;
};

// Group the seven Wafer Fab studies by the operations their controllers own.
// Rows are independent studies, even when they share a decision.
function studies(): {scope: string; tasks: Task[]}[] {
  return [
    {
      scope: translate({id: 'fab.single', message: 'Single operation'}),
      tasks: [
        {
          id: 'dispatch', controls: ['dispatch'],
          name: translate({id: 'fab.dispatch.name', message: 'Shorten gaps between scanner lots'}),
          explanation: translate({id: 'fab.dispatch.why', message: 'The model ranks ready lots by priority and ready time. For each lot, choose the closest eligible scanner or favor the longest-idle one within 5 m of extra travel.'}),
          objectives: translate({id: 'fab.dispatch.goal', message: 'Reduce the time between successive lots on each scanner and the part of that gap spent waiting for vehicle assignment.'}),
        },
        {
          id: 'traffic', controls: ['assign_oht'],
          name: translate({id: 'fab.traffic.name', message: 'Reduce empty travel and waiting'}),
          explanation: translate({id: 'fab.traffic.why', message: 'When several vehicles are idle, which should pick up a carrier? The nearest one may need to wait for a reserved track segment. The model handles routing.'}),
          objectives: translate({id: 'fab.traffic.goal', message: 'Reduce empty travel distance and waiting time on tracks and at ports.'}),
        },
        {
          id: 'stocker', controls: ['select_stocker'],
          name: translate({id: 'fab.stocker.name', message: 'Reduce moves and loaded travel'}),
          explanation: translate({id: 'fab.stocker.why', message: 'For temporary storage, should the carrier go to the closest stocker with space or the one with the most free slots? The next trip starts there.'}),
          objectives: translate({id: 'fab.stocker.goal', message: 'Make fewer transfers and travel a shorter distance with a carrier on board.'}),
        },
        {
          id: 'furnace', controls: ['pair_furnace'],
          name: translate({id: 'fab.furnace.name', message: 'Reduce single-lot furnace runs'}),
          explanation: translate({id: 'fab.furnace.why', message: 'The model pairs lots of the same product at the same step. If a lot is still alone after 10 minutes, release it for processing or wait up to 2 more minutes for a match.'}),
          objectives: translate({id: 'fab.furnace.goal', message: 'Reduce the number of single-lot furnace runs and finish the last lot sooner.'}),
        },
      ],
    },
    {
      scope: translate({id: 'fab.shared', message: 'Coordinated operations'}),
      tasks: [
        {
          id: 'rush', controls: ['dispatch', 'assign_oht'],
          name: translate({id: 'fab.rush.name', message: 'Finish hot lots sooner'}),
          explanation: translate({id: 'fab.rush.why', message: 'The model gives hot lots priority. Tool assignment sets their destination. Vehicle choice affects how quickly they can get there.'}),
          objectives: translate({id: 'fab.rush.goal', message: 'Finish the last hot lot sooner while also reducing the time to finish all lots.'}),
        },
        {
          id: 'capacity', controls: ['assign_oht', 'select_stocker'],
          name: translate({id: 'fab.capacity.name', message: 'Move carriers during maintenance'}),
          explanation: translate({id: 'fab.capacity.why', message: 'Four of 24 vehicles are offline for the entire run. The other 20 share the tracks. Each stocker choice sets the next pickup location.'}),
          objectives: translate({id: 'fab.capacity.goal', message: 'Have more lots finish their modeled steps in the first 12 hours and finish the last lot sooner.'}),
        },
      ],
    },
    {
      scope: translate({id: 'fab.all', message: 'All four operations'}),
      tasks: [{
        id: 'joint', controls: ['dispatch', 'assign_oht', 'select_stocker', 'pair_furnace'],
        name: translate({id: 'fab.joint.name', message: 'Balance output and transport delays'}),
        explanation: translate({id: 'fab.joint.why', message: 'Batching affects when lots move. Tool and stocker choices set destinations. All moves share one fleet.'}),
        objectives: translate({id: 'fab.joint.goal', message: 'Finish more lots per shift and clear the last lot sooner. Reduce empty travel and time waiting for vehicle assignment between scanner lots.'}),
      }],
    },
  ];
}

export default function FabTaskMap() {
  const operations = fabOperations();
  const columns = Object.keys(operations) as Operation[];
  const groups = studies();
  const detail = useRef<HTMLDivElement>(null);
  const [selected, setSelected] = useState('capacity');
  const current = groups.flatMap(group => group.tasks).find(task => task.id === selected)!;

  function select(id: string) {
    setSelected(id);
    // Below the tablet breakpoint the explanation sits under all seven rows.
    const panel = detail.current;
    if (panel && panel.getBoundingClientRect().top > window.innerHeight - 160) {
      panel.scrollIntoView({block: 'center', behavior: 'instant'});
    }
  }

  return (
    <figure className={s.map} id="fab-tasks" aria-labelledby="fab-title">
      <div className={s.chart}>
        <div className={s.head}>
          <div className={s.key}>
            <strong id="fab-title"><Translate id="fab.key">Wafer fab simulation</Translate></strong>
            <div className={s.legend}>
              <span><i aria-hidden="true" /><Translate id="fab.dot">Controlled decision</Translate></span>
              <span><i aria-hidden="true" /><Translate id="fab.link">Joint control</Translate></span>
            </div>
            <span><Translate id="fab.hint">Choose a task to explore it.</Translate></span>
          </div>
          {columns.map(op => (
            <div key={op} className={s.op} data-active={current.controls.includes(op)}>
              <svg viewBox="0 0 80 52" fill="none" stroke="currentColor" strokeWidth="1.65" strokeLinejoin="round" strokeLinecap="round" aria-hidden="true">
                {operations[op].icon}
              </svg>
              <span className={s.full}>{operations[op].name}</span>
              <span className={s.short}>{operations[op].short}</span>
            </div>
          ))}
        </div>
        {groups.map(({scope, tasks}) => (
          <div className={s.band} key={scope}>
            <span className={s.scope}>{scope}</span>
            <div className={s.rows}>
              {tasks.map(task => (
                <button key={task.id} type="button" className={s.row} data-task={task.id}
                  aria-pressed={selected === task.id} aria-controls="fab-task-detail"
                  aria-label={[scope, task.name, ...task.controls.map(op => operations[op].name)].join(' · ')}
                  onClick={() => select(task.id)}>
                  <span className={s.name}>{task.name}</span>
                  {columns.map((op, i) => (
                    <span aria-hidden="true" key={op} className={s.track} data-operation={op}
                      data-controlled={task.controls.includes(op)}
                      data-join={task.controls.includes(op) && task.controls.includes(columns[i + 1])}>
                      {task.controls.includes(op) && <span />}
                    </span>
                  ))}
                </button>
              ))}
            </div>
          </div>
        ))}
      </div>
      <div ref={detail} className={s.detail} aria-live="polite" aria-atomic="true" id="fab-task-detail">
        <strong>{current.name}</strong>
        <p>{current.explanation}</p>
        <div className={s.sub}><Translate id="fab.controls">Controlled operations</Translate></div>
        <div className={s.operations}>
          {current.controls.map(op => (
            <div key={op}><span>{operations[op].name}</span><code>{op}</code></div>
          ))}
        </div>
        <div className={s.sub}><Translate id="fab.objectives">Objectives</Translate></div>
        <p>{current.objectives}</p>
      </div>
      <figcaption className={s.caption}>
        <span><Translate id="fab.scope">Seven tasks share one interface. The model uses synthetic data and partial process routes, without calibration to a production fab.</Translate></span>
        <Link to="/docs/scenes#fab-model"><Translate id="fab.sources">Model assumptions and sources</Translate> →</Link>
      </figcaption>
    </figure>
  );
}
