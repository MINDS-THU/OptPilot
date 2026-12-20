import archive from '@site/static/media/systems/details/archive.webp';
import batching from '@site/static/media/systems/details/batching.webp';
import cluster from '@site/static/media/systems/details/cluster.webp';
import compute from '@site/static/media/systems/details/compute.webp';
import contexts from '@site/static/media/systems/details/contexts.webp';
import execution from '@site/static/media/systems/details/execution.webp';
import processes from '@site/static/media/systems/details/processes.webp';
import replicas from '@site/static/media/systems/details/replicas.webp';
import samples from '@site/static/media/systems/details/samples.webp';
import schedule from '@site/static/media/systems/details/schedule.webp';
import time from '@site/static/media/systems/details/time.webp';
import tokens from '@site/static/media/systems/details/tokens.webp';
import training from '@site/static/media/systems/details/training.webp';
import weights from '@site/static/media/systems/details/weights.webp';
import workflow from '@site/static/media/systems/details/workflow.webp';

const drawings = {
  archive, batching, cluster, compute, contexts, execution, processes, replicas,
  samples, schedule, time, tokens, training, weights, workflow,
};

type SketchProps = {
  name: keyof typeof drawings;
  x: number;
  y: number;
  width: number;
  height: number;
};

// Keep the illustrations language-independent. The parent SVG supplies the
// accessible description, translated labels, and connections between steps.
export default function Sketch({name, ...bounds}: SketchProps) {
  return <image href={drawings[name]} {...bounds} aria-hidden="true" />;
}
