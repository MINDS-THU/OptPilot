import type {ReactNode} from 'react';
import Translate from '@docusaurus/Translate';
import styles from './styles.module.css';

export function DefinitionModel(): ReactNode {
  return (
    <figure className={styles.definitions}>
      <figcaption className={styles.modelHead}>
        <span className={styles.modelLabel}><Translate id="systemModel.relation.eyebrow">Definition model</Translate></span>
        <span><Translate id="systemModel.relation.caption">From a decision interface to an experiment</Translate></span>
      </figcaption>
      <div className={styles.inputGroups}>
        <div className={styles.inputGroup}>
          <p className={styles.groupLabel}><Translate id="systemModel.relation.system">The system</Translate></p>
          <div className={styles.modelNode}>
            <strong><Translate id="systemModel.type.interface">Environment Interface</Translate></strong>
            <span><Translate id="systemModel.relation.interface">Specifies the inputs and outputs of each operation and the events the system reports.</Translate></span>
          </div>
          <p className={styles.modelEdge}><span aria-hidden="true">↑</span> <Translate id="systemModel.relation.implements">Implements</Translate></p>
          <div className={styles.modelNode}>
            <strong><Translate id="systemModel.type.environment">Environment</Translate></strong>
            <span><Translate id="systemModel.relation.environment">A specific implementation of the interface.</Translate></span>
          </div>
        </div>
        <div className={styles.inputGroup}>
          <p className={styles.groupLabel}><Translate id="systemModel.relation.decision">The decision</Translate></p>
          <div className={styles.modelNode}>
            <strong><Translate id="systemModel.type.task">Task</Translate></strong>
            <span><Translate id="systemModel.relation.task">Selects the decisions to control and defines objectives and constraints.</Translate></span>
          </div>
          <p className={styles.modelEdge}><span aria-hidden="true">↑</span> <Translate id="systemModel.relation.forTask">Reference the Task version</Translate></p>
          <div className={styles.splitNodes}>
            <div className={styles.modelNode}>
              <strong><Translate id="systemModel.type.instance">Task Instance</Translate></strong>
              <span><Translate id="systemModel.relation.instance">Sets the conditions for one case.</Translate></span>
            </div>
            <div className={styles.modelNode}>
              <strong><Translate id="systemModel.type.candidate">Candidate</Translate></strong>
              <span><Translate id="systemModel.relation.candidate">Supplies values or a decision program.</Translate></span>
            </div>
          </div>
        </div>
      </div>
      <p className={styles.interfaceEdge}><span aria-hidden="true">↖</span> <Translate id="systemModel.relation.usesInterface">The Task references the Environment Interface.</Translate></p>
      <p className={styles.versionEdge}><span aria-hidden="true">↓</span> <Translate id="systemModel.relation.selects">Evaluation selects specific versions</Translate></p>
      <div className={styles.outputGroup}>
        <div className={styles.modelNode}>
          <strong><Translate id="systemModel.type.evaluation">Evaluation</Translate></strong>
          <span><Translate id="systemModel.relation.evaluation">Connects cases, participants, and environments. Sets the procedure, permissions, and trial budget.</Translate></span>
        </div>
        <span className={styles.resultEdge} aria-hidden="true">→</span>
        <div className={styles.modelNode} data-record="">
          <strong><Translate id="systemModel.relation.measurementName">Saved measurement</Translate></strong>
          <span><Translate id="systemModel.relation.measurement">Retains measured results and references to the run that produced them.</Translate></span>
        </div>
      </div>
    </figure>
  );
}
