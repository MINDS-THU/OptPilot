import {translate} from '@docusaurus/Translate';
import Sketch from './Sketch';
import s from './diagrams.module.css';

export default function ModelSystem() {
  return (
    <svg className={s.diagram} viewBox="0 0 420 356" role="img" strokeLinecap="round" strokeLinejoin="round"
      aria-label={translate({id: 'models.alt', message: 'GPUs support distributed training and online inference. Selected model weights are deployed to replicas. Requests are routed to replicas and batched at each inference step.'})}>
      <Sketch name="cluster" x={0} y={1} width={211} height={78} />
      <text x="216" y="32" className={s.title}>{translate({id: 'models.cluster', message: 'GPU server cluster'})}</text>
      <text x="216" y="57" className={s.detail}>{translate({id: 'models.resources', message: 'Compute, memory, network'})}</text>
      <path d="M100 77v20m-4-5 4 5 4-5M100 84h213v13m-4-5 4 5 4-5" className={s.control} />
      <g textAnchor="middle">
        <text x="100" y="119" className={s.title}>{translate({id: 'models.training', message: 'Distributed training'})}</text>
        <text x="313" y="119" className={s.title}>{translate({id: 'models.inference', message: 'Online inference'})}</text>
        <Sketch name="training" x={8} y={125} width={184} height={75} />
        <Sketch name="batching" x={216} y={125} width={194} height={75} />
        <text x="100" y="220" className={s.detail}>{translate({id: 'models.parallel', message: 'Data and model parallelism'})}</text>
        <text x="313" y="220" className={s.detail}>{translate({id: 'models.batching', message: 'Routing and batching'})}</text>
        <path d="M86 230v13m-4-5 4 5 4-5M324 243v-13m-4 5 4-5 4 5" className={s.control} />
        <Sketch name="weights" x={40} y={248} width={92} height={74} />
        <Sketch name="replicas" x={241} y={248} width={166} height={74} />
        <path className={s.control} d="M131 292h110m-6-5 6 5-6 5" />
        <text x="186" y="280" className={s.link}>{translate({id: 'models.deploy', message: 'Test and deploy'})}</text>
        <text x="86" y="345" className={s.label}>{translate({id: 'models.weights', message: 'Model weights'})}</text>
        <text x="324" y="345" className={s.label}>{translate({id: 'models.replicas', message: 'Model replicas'})}</text>
      </g>
    </svg>
  );
}
