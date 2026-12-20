import {translate} from '@docusaurus/Translate';

export function definitions() {
  return {
    EnvironmentInterface: {
      name: translate({id: 'core.interface', message: 'Environment interface'}),
      caption: translate({id: 'core.interface.caption', message: '4 operations · 1 event'}),
      definition: translate({id: 'core.interface.definition', message: 'An environment interface defines how programs interact with a system. It lists the operations and observable events. For each operation, it specifies when a program can submit a decision, what form it takes and what the system returns.'}),
      usage: translate({id: 'core.interface.usage', message: 'A decision can take the form of parameters, source code, a plan or a command. A program can submit a decision on its own or respond to a request from the system. Each operation can support either mode or both.'}),
      example: [
        {
          label: translate({id: 'core.interface.label1', message: 'Four operations and one event'}),
          text: translate({id: 'core.interface.note1', message: 'The model can request a tool assignment, a furnace batch, a stocker or a vehicle. It reports production data in a finished event at the end of the simulation.'}),
        },
        {
          label: translate({id: 'core.interface.label2', message: 'When the program chooses a vehicle'}),
          text: translate({id: 'core.interface.note2', message: 'When multiple vehicles are available, the model sends an assign_oht request with idle times and pickup estimates. The program returns one ID in choice. Of 3,681 dispatches in the first 12 hours of each run, 3,662 had just one available vehicle. Only 19 required a choice.'}),
        },
        {
          label: translate({id: 'core.interface.label3', message: 'Can a vehicle move before a request?'}),
          text: translate({id: 'core.interface.note3', message: 'The program can only respond to a request. To preposition an idle vehicle, it would need an operation to send the vehicle to a waiting point in advance. The model would also need to account for that trip on shared tracks.'}),
        },
      ],
      codeNote: translate({id: 'core.first', message: 'Read the saved interface by version ID (ref) using the Wafer Fab 0.3.0 project and its Python dependencies. All four operations use on_request. For assign_oht, choice holds the vehicle ID. The finished event reports shift output and the last lot’s completion time.'}),
    },
    Environment: {
      name: translate({id: 'core.environment', message: 'Environment'}),
      caption: translate({id: 'core.environment.caption', message: '300 mm wafer fab'}),
      definition: translate({id: 'core.environment.definition', message: 'An environment implements the interface and captures how the system you want to optimize behaves. It lets you observe how the system responds to a decision and how its state changes over time.'}),
      usage: translate({id: 'core.environment.usage', message: 'An environment can run the software project you want to optimize or use a simulation model to track how the system changes over time. It can also be a client with permission to send commands to a live system and read its state.'}),
      example: [
        {
          label: translate({id: 'core.environment.label1', message: 'After a vehicle is selected'}),
          text: translate({id: 'core.environment.note1', message: 'Here the environment is a simulation of a 300 mm wafer fab. The dispatch program returns a vehicle ID. The model reserves track segments, simulates pickup and delivery, and updates the vehicle’s position and availability.'}),
        },
        {
          label: translate({id: 'core.environment.label2', message: 'Why the closest vehicle may arrive later'}),
          text: translate({id: 'core.environment.note2', message: 'Vehicles share tracks. On the next request, a nearby vehicle might have to wait for a track segment to clear. A vehicle farther away could reach pickup first.'}),
        },
      ],
      codeNote: translate({id: 'core.environment.code', message: 'The environment_interface field identifies the interface version. The provider_source snapshot contains the model and its adapter. Both evaluations run python provider.py to start the same version of the simulation.'}),
    },
    Task: {
      name: translate({id: 'core.task', message: 'Task'}),
      caption: translate({id: 'core.task.caption', message: 'Transport during maintenance'}),
      definition: translate({id: 'core.task.definition', message: 'A task selects the decisions to optimize from the environment interface. It defines what a candidate can observe and do, which constraints apply and how to score the outcome.'}),
      usage: translate({id: 'core.task.usage', message: 'One interface can support many tasks. A task can be reused across environments that implement the same interface version. The evaluation selects which environment to use.'}),
      example: [
        {
          label: translate({id: 'core.task.label1', message: 'Two transport decisions'}),
          text: translate({id: 'core.task.note1', message: 'The program chooses among available vehicles (assign_oht) and stockers (select_stocker). The model keeps its default rules for tool assignment and furnace batching.'}),
        },
        {
          label: translate({id: 'core.task.label2', message: 'Objectives'}),
          text: translate({id: 'core.task.note2', message: 'Maximize the number of lots that finish their modeled steps in 12 hours and minimize the time until the last lot finishes.'}),
        },
        {
          label: translate({id: 'core.task.label3', message: 'Completion requirements'}),
          text: translate({id: 'core.task.note3', message: 'Check total lots completed, hot lots completed and processing steps finished. The task instance sets a minimum for each.'}),
        },
      ],
      codeNote: translate({id: 'core.task.code', message: 'The controlled list selects the two decisions assigned to the program. The goals specify which measure to maximize, which to minimize and which three constraints to check.'}),
    },
    TaskInstance: {
      name: translate({id: 'core.instance', message: 'Task instance'}),
      caption: translate({id: 'core.instance.caption', message: '20 vehicles · 360 lots'}),
      definition: translate({id: 'core.instance.definition', message: 'A task instance defines a concrete case of a task by specifying the inputs, available resources and limits for an experiment.'}),
      usage: translate({id: 'core.instance.usage', message: 'Hold the instance fixed to compare candidates. Vary inputs or resource limits across instances to see how a candidate performs as conditions change.'}),
      example: [
        {
          label: translate({id: 'core.instance.label1', message: 'Fleet during maintenance'}),
          text: translate({id: 'core.instance.note1', message: 'Four of the 24 vehicles are out for maintenance. Both candidates have the same 20 vehicles available.'}),
        },
        {
          label: translate({id: 'core.instance.label2', message: 'Production plan for 360 lots'}),
          text: translate({id: 'core.instance.note2', message: 'At the start, 144 lots are in process and another 216 are scheduled for release. The model counts output at hour 12 and continues to track when the last lot finishes.'}),
        },
        {
          label: translate({id: 'core.instance.label3', message: 'Requirements by hour 48'}),
          text: translate({id: 'core.instance.note3', message: 'All 360 lots, including 23 hot lots, must finish within 48 hours. Together they have 7,482 processing steps left to complete.'}),
        },
      ],
      codeNote: translate({id: 'core.instance.code', message: 'The initial settings specify the fleet size. The horizon_seconds field sets the simulation time limit. The limits supply the three minimum completion counts required by the task.'}),
    },
    Candidate: {
      name: translate({id: 'core.policies', message: 'Candidate'}),
      caption: translate({id: 'core.policies.caption', message: 'Two dispatch rules'}),
      definition: translate({id: 'core.policies.definition', message: 'A candidate supplies decisions for a task. It can provide fixed values, such as parameters or a schedule, or a program that makes decisions at runtime using the observations the task allows.'}),
      usage: translate({id: 'core.policies.usage', message: 'When a task calls for repeated decisions, the same candidate can make different choices as the system changes.'}),
      example: [
        {
          label: translate({id: 'core.policies.label1', message: 'Same lot, different choices'}),
          text: translate({id: 'core.policies.note1', message: 'Both candidates select the nearest stocker with space. Only the dispatch rule changes. The rules first choose different vehicles 20 hours and 37 minutes into the run, when lot L0058 is ready for pickup.'}),
        },
        {
          label: translate({id: 'core.policies.label2', message: 'Longest idle · oldest'}),
          text: translate({id: 'core.policies.note2', message: 'V08 has been idle for 20.7 seconds and V09 for 11.7 seconds. This rule sends V08.'}),
        },
        {
          label: translate({id: 'core.policies.label3', message: 'Earliest pickup · nearest'}),
          text: translate({id: 'core.policies.note3', message: 'With track reservations included, V09 needs about 155 seconds to reach pickup and V08 needs 203. This rule sends V09.'}),
        },
      ],
      codeNote: translate({id: 'core.policies.code', message: 'The policy option tells controller.py which rule to use. Each candidate stores the program and its settings. The program returns a single vehicle ID for each dispatch request.'}),
    },
    Evaluation: {
      name: translate({id: 'core.evaluation', message: 'Evaluation'}),
      caption: translate({id: 'core.evaluation.caption', message: 'One per candidate'}),
      definition: translate({id: 'core.evaluation.definition', message: 'An evaluation is an experiment plan. It specifies which environments, task instances and candidates to use, and the procedure for running the experiment and recording results.'}),
      usage: translate({id: 'core.evaluation.usage', message: 'Registering the plan saves its references to specific object versions. Running it creates a record that links the outcome to the code and settings used.'}),
      example: [
        {
          label: translate({id: 'core.evaluation.label1', message: 'One evaluation per dispatch rule'}),
          text: translate({id: 'core.evaluation.note1', message: 'One evaluation uses the longest-idle rule and the other uses the earliest-pickup rule. Both use the same fab model, maintenance scenario and procedure.'}),
        },
        {
          label: translate({id: 'core.evaluation.label2', message: 'Testing a third rule'}),
          text: translate({id: 'core.evaluation.note2', message: 'Register a new candidate and create an evaluation for it. Reuse the same environment, instance and procedure to compare all three rules under the same conditions.'}),
        },
      ],
      codeNote: translate({id: 'core.evaluation.code', message: 'The loop registers one evaluation per candidate. Only the candidate assigned to the controller role changes. The environment, instance and procedure.py stay fixed.'}),
    },
  };
}
