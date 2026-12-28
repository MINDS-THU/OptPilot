"""Asteria: deterministic logistics and production simulation, in metres and seconds.

This is a capacity/queue/kinematic model, not rigid-body machinery physics. The
coordinator exclusively advances the owner. Three replaceable DecisionGateways
route assignments, lift service and maintenance through ordinary event ports.
"""
from __future__ import annotations
# Modified for the OptPilot example: candidate tasks use a policy-neutral
# oldest-first window, and the built-in dispatch mode is hidden from candidates.
from dataclasses import dataclass, field, asdict
from collections import deque
from pathlib import Path
from typing import TYPE_CHECKING
import copy, hashlib, json, math
import numpy as np

if TYPE_CHECKING:
    from simforge.research.build import BuildContext

ROOT = Path(__file__).parent
DT = 1.0
MOBILE_COUNT = 13
TASK_SLOTS = 16
DISPATCH_N = 1 + MOBILE_COUNT * TASK_SLOTS + MOBILE_COUNT
LIFT_SLOTS = 12
LIFT_N = 37
MAINTENANCE_SLOTS = 16
MAINT_N = 65
DECISION_PERIODS = {'dispatch': 2, 'lift_scheduler': 3, 'maintenance': 5}
STAGES = ('receiving','warehouse','machining','assembly','inspection','packaging','outbound','shipping')
STATIONS = {
    'receiving': (0,-29.,-19.), 'warehouse': (0,-17.,-13.),
    'machining': (1,-25.,2.), 'assembly': (1,15.,2.),
    'inspection': (2,-25.,2.), 'packaging': (2,8.,2.),
    'outbound': (2,29.,2.), 'shipping': (0,28.,-19.),
}
BUFFER_CAPACITY = {'machining':6,'assembly':6,'inspection':2,'packaging':2}
CHARGERS = [(0,27.,19.),(1,27.,19.),(2,27.,19.)]
MACHINE_DEFS = ([('C%02d'%(i+1),'machining',1,x,z,90.) for i,(x,z) in enumerate((x,z) for z in [-13.,-4.] for x in [-25.,-13.,-1.])]
 + [('R%02d'%(i+1),'assembly',1,x,z,72.) for i,(x,z) in enumerate((x,z) for z in [-13.,-3.] for x in [13.,23.,33.])]
 + [('Q01','inspection',2,-25.,-10.,48.),('Q02','inspection',2,-13.,-10.,48.),
    ('P01','packaging',2,8.,-12.,40.),('P02','packaging',2,21.,-12.,40.)])


def rng_for(seed, component):
    value = f'simforge-research-v1\0{seed}\0{component}'.encode()
    return np.random.default_rng(int.from_bytes(hashlib.sha256(value).digest()[:16], 'big'))


@dataclass
class Job:
    id: str
    priority: int
    deadline: float
    created: float
    stage: str = 'receiving'
    state: str = 'waiting'
    floor: int = 0
    x: float = -29
    z: float = -19
    reworks: int = 0
    holder: str | None = None
    ready_at: float = 0


@dataclass
class Task:
    id: str
    job: str
    target: str
    src: tuple
    dst: tuple
    created: float
    assigned: str | None = None


@dataclass
class Agent:
    id: str
    kind: str
    floor: int
    x: float
    z: float
    state: str = 'idle'
    battery: float = 100
    job: str | None = None
    task: str | None = None
    path: list = field(default_factory=list)
    destination: tuple | None = None
    after_move: str = ''
    lift: str | None = None
    yaw: float = 0
    wait: float = 0
    blocked: float = 0
    distance: float = 0
    cooldown: float = 0
    repair: str | None = None


@dataclass
class Machine:
    id: str
    kind: str
    floor: int
    x: float
    z: float
    cycle: float
    state: str = 'idle'
    job: str | None = None
    remaining: float = 0
    duration: float = 1
    busy: float = 0
    down: float = 0
    completed: int = 0
    next_fault: float = 900
    repair_by: str | None = None
    output_job: str | None = None


@dataclass
class Lift:
    id: str
    x: float
    z: float
    floor: int = 0
    y: float = 0
    state: str = 'idle'
    from_floor: int = 0
    to_floor: int = 0
    occupant: str | None = None
    queue: list = field(default_factory=list)
    remaining: float = 0
    duration: float = 1
    trips: int = 0
    busy: float = 0


class Factory:
    """Single state owner: finite buffers, agents, machines, lift interlocks."""
    def __init__(self, seed=42, demand=1., dispatch='deadline', faults=True, epoch=0., rng_factory=None):
        self.seed = int(seed)
        self.time = float(epoch)
        self.epoch = float(epoch)
        self.config = {'demand':float(demand),'dispatch':dispatch,'faults':bool(faults)}
        self.rngs = {k:(rng_factory(k) if rng_factory else rng_for(seed,k)) for k in ['arrivals','process','faults','quality']}
        self.jobs = {}
        self.tasks = {}
        self.finished = []
        self.agents = []
        self.events = deque(maxlen=160)
        self.event_archive = []
        self.history = deque(maxlen=120)
        self.sequence = 0
        self.job_seq = self.task_seq = 0
        self.arrival_at = epoch + 18
        self.last_history = epoch - 30
        self.stats = {'created':0,'shipped':0,'on_time':0,'late':0,'reworks':0,'faults':0,'repairs':0,
                      'transfers':0,'lift_trips':0,'charging_sessions':0,'congestion_seconds':0.,
                      'merge_transfers':0,'buffer_wait_seconds':0.,'energy_kwh':0.,'lead_time_total':0.,'rejected_dispatches':0,'charge_seconds':0.,'max_wip':0}
        for i in range(10):
            f = [0,0,1,1,1,1,2,2,2,0][i]
            self.agents.append(Agent(f'AMR{i+1:02d}','amr',f,-31+i*5,9,battery=42+i*5))
        for i in range(3):
            self.agents.append(Agent(f'FL{i+1:02d}','forklift',0,-32+i*5,-21,battery=65+i*8))
        self.operators = [Agent('OP01','operator',1,-30,-18),Agent('OP02','operator',1,6,-19),
                          Agent('OP03','operator',2,-4,-18),Agent('OP04','operator',2,30,-18)]
        self.inspectors = [Agent('IN01','inspector',2,-23,-8.5),Agent('IN02','inspector',2,-11,-8.5)]
        self.inspector_break_due = [epoch+480,epoch+660]
        self.merge_owner = {stage:None for stage in BUFFER_CAPACITY}
        self.machines = [Machine(*definition,next_fault=epoch+float(self.rngs['faults'].uniform(420,1500))) for definition in MACHINE_DEFS]
        self.lifts = [Lift('F1',-34,18),Lift('F2',34,18),Lift('G1',0,20)]
        self.queues = {s:deque() for s in STAGES}
        self.emit('reset',f'Seed {seed}: 3 floors, 10 AMRs, 3 forklifts, 16 process stations',entity='factory')
        for i in range(9):
            self.create_job(initial=True)
        self.record_history()

    def emit(self, kind, message, severity='info', entity=None):
        self.sequence += 1
        self.events.append({'sequence':self.sequence,'time':self.time,'elapsed':self.time-self.epoch,
                            'kind':kind,'message':message,'severity':severity,'entity':entity})
        self.event_archive.append(dict(self.events[-1]))

    def create_job(self, initial=False):
        self.job_seq += 1
        priority = int(self.rngs['arrivals'].choice([1,2,3],p=[.52,.33,.15]))
        deadline = self.time + float(self.rngs['arrivals'].uniform(2100,3000)) / (1 if priority<3 else 1.35)
        j = Job(f'LOT-{self.job_seq:04d}',priority,deadline,self.time)
        self.jobs[j.id] = j
        self.stats['created'] += 1
        self.new_task(j,'warehouse')
        self.emit('arrival',f'{j.id} received · priority {priority} · due +{int(deadline-self.time)}s',entity=j.id)

    def new_task(self, job, target):
        self.task_seq += 1
        task = Task(f'T{self.task_seq:05d}',job.id,target,(job.floor,job.x,job.z),STATIONS[target],self.time)
        self.tasks[task.id] = task
        job.state = 'awaiting_transport'
        job.holder = None

    def task_candidates(self):
        # Candidate policies see the same oldest work rather than a
        # deadline-ranked window that would favor one heuristic.
        return sorted((t for t in self.tasks.values() if t.assigned is None),
                      key=lambda t:(t.created,t.id))[:TASK_SLOTS]

    def dispatch_observation(self):
        candidates = self.task_candidates()
        vehicles = np.zeros((MOBILE_COUNT,9),np.float32)
        tasks = np.zeros((TASK_SLOTS,10),np.float32)
        mask = np.zeros(DISPATCH_N,np.uint8);mask[0]=1
        for i,a in enumerate(self.agents):
            vehicles[i] = [a.floor,a.x,a.z,a.battery,a.state=='idle',a.kind=='forklift',a.wait,a.distance,a.state=='charging']
        for k,t in enumerate(candidates):
            j=self.jobs[t.job]
            tasks[k] = [1,*t.src,*t.dst,j.priority,j.deadline-self.time,self.time-t.created]
            for i,a in enumerate(self.agents):
                legal = a.state=='idle' and a.battery>12 and (a.kind=='amr' or (t.src[0]==t.dst[0]==0))
                # Warehouse receiving is a forklift operation; other movements use AMRs.
                legal = legal and (a.kind=='forklift' if t.target=='warehouse' else a.kind=='amr')
                if legal:mask[1+i*TASK_SLOTS+k]=1
        for i,a in enumerate(self.agents):
            if a.state=='idle' and a.battery<96:mask[1+MOBILE_COUNT*TASK_SLOTS+i]=1
        return {'vehicles':vehicles,'tasks':tasks,'action_mask':mask,
                'clock':np.array([self.time-self.epoch],np.float32)}

    def lift_observation(self):
        lifts=np.zeros((3,6),np.float32);requests=np.zeros((3,12,6),np.float32)
        mask=np.zeros(LIFT_N,np.uint8);mask[0]=1
        for i,l in enumerate(self.lifts):
            lifts[i]=[l.floor,l.y,l.state=='idle',len(l.queue),l.remaining,l.trips]
            for k,aid in enumerate(l.queue[:12]):
                a=self.agent(aid);j=self.jobs[a.job] if a.job else None
                requests[i,k]=[1,a.floor,a.destination[0],self.time-a.wait,j.priority if j else 1,(j.deadline-self.time) if j else 0]
                if l.state=='idle':mask[1+i*12+k]=1
        return {'lifts':lifts,'requests':requests,'action_mask':mask,'clock':np.array([self.time-self.epoch],np.float32)}

    def maintenance_observation(self):
        workers=np.zeros((4,4),np.float32);machines=np.zeros((16,6),np.float32)
        mask=np.zeros(MAINT_N,np.uint8);mask[0]=1
        for i,a in enumerate(self.operators):workers[i]=[a.floor,a.x,a.z,a.state=='idle']
        for k,m in enumerate(self.machines):
            machines[k]=[m.floor,m.x,m.z,m.state=='fault',m.job is not None,m.down]
            for i,a in enumerate(self.operators):
                if a.state=='idle' and a.floor==m.floor and m.state=='fault' and m.repair_by is None:mask[1+i*16+k]=1
        return {'workers':workers,'machines':machines,'action_mask':mask,'clock':np.array([self.time-self.epoch],np.float32)}

    def agent(self, aid):return next(a for a in self.agents if a.id==aid)

    def assign(self, payload):
        if payload['kind']=='hold':return
        a=self.agent(payload['agent'])
        if payload['kind']=='charge':
            a.state='to_charge';a.job=a.task=None
            self.navigate(a,(a.floor,27 if a.kind=='amr' else -27,19 if a.kind=='amr' else 20),'charging')
            return
        t=self.tasks.get(payload['task'])
        if t is None or t.assigned is not None or a.state!='idle':
            self.stats['rejected_dispatches']+=1;return
        t.assigned=a.id;a.task=t.id;a.job=t.job;a.state='to_pickup'
        self.jobs[t.job].holder=a.id
        self.navigate(a,t.src,'pickup')
        self.emit('dispatch',f'{a.id} assigned {t.job} → {t.target}',entity=a.id)

    def navigate(self,a,destination,after):
        a.destination=tuple(destination);a.after_move=after
        if a.floor!=destination[0]:
            l=min(self.lifts,key=lambda l: abs(a.x-l.x)+abs(a.z-l.z)+len(l.queue)*18+(0 if l.state=='idle' else 15))
            a.lift=l.id
            a.path=self.route(a,(l.x,l.z));a.state='to_lift'
        else:
            a.lift=None;a.path=self.route(a,(destination[1],destination[2]))
            if a.state not in ('to_pickup','to_charge'):a.state='transport'

    def route(self,a,target):
        x,z=target
        # Keep one waypoint so tick_agents triggers arrival without a lane detour.
        if abs(x-a.x)+abs(z-a.z)<=.05:
            return [(x,z)]
        lane=9. if x>=a.x else 13.
        points=[(a.x,lane),(x,lane),(x,z)]
        return [p for p in points if abs(p[0]-a.x)+abs(p[1]-a.z)>.05]

    def arrived(self,a):
        if a.state=='to_lift':
            l=next(l for l in self.lifts if l.id==a.lift)
            if a.id not in l.queue:l.queue.append(a.id)
            a.state='waiting_lift';a.wait=self.time
            self.emit('lift_queue',f'{a.id} waiting at {l.id} · L{a.floor+1} → L{a.destination[0]+1}',entity=l.id)
            return
        if a.after_move=='pickup':
            a.state='loading';a.cooldown=5
        elif a.after_move=='dropoff':
            a.state='waiting_buffer';self.begin_unload(a)
        elif a.after_move=='charging':
            a.state='charging';self.stats['charging_sessions']+=1
            self.emit('charging',f'{a.id} charging at {a.battery:.0f}%',entity=a.id)

    def begin_unload(self,a):
        t=self.tasks[a.task]
        if t.target in BUFFER_CAPACITY:
            owner=self.merge_owner[t.target]
            if owner is not None or len(self.queues[t.target])>=BUFFER_CAPACITY[t.target]:
                a.state='waiting_buffer'
                return False
            self.merge_owner[t.target]=a.id
        a.state='unloading';a.cooldown=8 if t.target in BUFFER_CAPACITY else 4
        return True

    def complete_drop(self,a):
        t=self.tasks.pop(a.task);j=self.jobs[t.job]
        if t.target in BUFFER_CAPACITY:
            self.merge_owner[t.target]=None;self.stats['merge_transfers']+=1
            self.emit('conveyor_merge',f'{t.job} passed {t.target} feeder merge',entity=t.target)
        j.floor,j.x,j.z=t.dst;j.stage=t.target;j.holder=None;j.state='queued'
        self.stats['transfers']+=1
        if t.target=='warehouse':j.ready_at=self.time+12
        elif t.target=='outbound':j.ready_at=self.time+18
        elif t.target=='shipping':
            j.state='shipped';self.finished.append(j.id);self.stats['shipped']+=1
            late=self.time>j.deadline;self.stats['late' if late else 'on_time']+=1
            self.stats['lead_time_total']+=self.time-j.created
            self.emit('shipment',f'{j.id} shipped · lead {int(self.time-j.created)}s'+(' · late' if late else ' · on time'),'warning' if late else 'success',j.id)
        else:self.queues[t.target].append(j.id)
        a.job=a.task=None;a.destination=None;a.state='idle';a.path=[];a.blocked=0

    def schedule_lift(self,payload):
        if payload is None:return
        l=next(l for l in self.lifts if l.id==payload['lift']);aid=payload['agent']
        if l.state!='idle' or aid not in l.queue:return
        a=self.agent(aid);l.queue.remove(aid);l.occupant=aid
        l.from_floor=l.floor;l.to_floor=a.floor
        l.duration=l.remaining=4+abs(l.floor-a.floor)*6
        l.state='positioning'

    def tick_lifts(self,dt):
        for l in self.lifts:
            if l.state=='idle':continue
            l.busy+=dt;l.remaining-=dt
            frac=max(0,min(1,1-l.remaining/l.duration))
            l.y=7*(l.from_floor+(l.to_floor-l.from_floor)*frac)
            a=self.agent(l.occupant)
            if l.state=='carrying':
                a.x=l.x;a.z=l.z;a.floor=l.from_floor
            if l.remaining>0:continue
            l.floor=l.to_floor;l.y=7*l.floor
            if l.state=='positioning':
                l.state='carrying';a.state='in_lift'
                l.from_floor=l.floor;l.to_floor=a.destination[0];l.duration=l.remaining=6+abs(l.to_floor-l.floor)*6
            else:
                a.floor=l.floor;a.x=l.x;a.z=l.z;a.state='transport';a.lift=None
                a.path=self.route(a,(a.destination[1],a.destination[2]))
                l.occupant=None;l.state='idle';l.trips+=1;self.stats['lift_trips']+=1
                self.emit('lift_arrival',f'{a.id} released from {l.id} at L{l.floor+1}',entity=l.id)

    def fault(self,mid=None):
        candidates=[m for m in self.machines if m.state not in ('fault','repair')]
        if not candidates:return
        m=next((m for m in candidates if m.id==mid),None) if mid and mid!='random' else candidates[int(self.rngs['faults'].integers(len(candidates)))]
        if not m:return
        m.state='fault';m.repair_by=None;self.stats['faults']+=1
        self.emit('fault',f'{m.id} interlock fault · operator service required','warning',m.id)

    def repair_assign(self,payload):
        if payload is None:return
        a=next(a for a in self.operators if a.id==payload['worker']);m=next(m for m in self.machines if m.id==payload['machine'])
        if a.state!='idle' or m.state!='fault' or m.repair_by:return
        a.state='responding';a.repair=m.id;a.path=[(m.x,m.z+2)];m.repair_by=a.id
        self.emit('maintenance_dispatch',f'{a.id} dispatched to {m.id}',entity=a.id)

    def tick_operators(self,dt):
        for a in self.operators:
            if a.state=='responding':
                x,z=a.path[0];d=math.hypot(x-a.x,z-a.z);step=min(d,1.25*dt)
                if d>.01:a.yaw=math.atan2(x-a.x,z-a.z);a.x+=(x-a.x)*step/d;a.z+=(z-a.z)*step/d
                if d<=step+.01:
                    m=next(m for m in self.machines if m.id==a.repair);m.state='repair';a.state='repairing';a.cooldown=float(self.rngs['faults'].uniform(55,105))
            elif a.state=='repairing':
                a.cooldown-=dt
                if a.cooldown<=0:
                    m=next(m for m in self.machines if m.id==a.repair);m.state='working' if m.job else 'blocked_output' if m.output_job else 'idle';m.repair_by=None
                    m.next_fault=self.time+float(self.rngs['faults'].uniform(750,1800));a.state='idle';a.repair=None;self.stats['repairs']+=1
                    self.emit('recovery',f'{m.id} restored by {a.id}; retained job resumes','success',m.id)

    def tick_agents(self,dt):
        # Two one-way trunk lanes; reservation blocks nearby moving vehicles at
        # crossings. Service pockets have multi-pallet capacity, not body contact.
        occupied={}
        for a in self.agents:
            if a.path and a.state!='in_lift':occupied[(a.floor,round(a.x/2),round(a.z/2))]=a.id
        ordered=sorted(self.agents,key=lambda a:(-a.blocked, self.jobs[a.job].deadline if a.job else math.inf,a.id))
        for a in ordered:
            if a.state=='charging':
                a.battery=min(100,a.battery+.3*dt);self.stats['charge_seconds']+=dt;self.stats['energy_kwh']+=.0016*dt
                if a.battery>=94:a.state='idle';self.emit('charged',f'{a.id} ready · {a.battery:.0f}%',entity=a.id)
                continue
            if a.state=='waiting_buffer':
                if not self.begin_unload(a):self.stats['buffer_wait_seconds']+=dt
                continue
            if a.state in ('loading','unloading'):
                a.cooldown-=dt
                if a.cooldown<=0:
                    if a.state=='loading':
                        t=self.tasks[a.task];j=self.jobs[t.job];j.state='transport';a.state='transport'
                        self.navigate(a,t.dst,'dropoff')
                    else:self.complete_drop(a)
                continue
            if a.state in ('waiting_lift','in_lift'):continue
            if not a.path:continue
            x,z=a.path[0];dx,dz=x-a.x,z-a.z;d=math.hypot(dx,dz)
            if d<.05:
                a.path.pop(0)
                if not a.path:self.arrived(a)
                continue
            speed=1.8 if a.kind=='amr' else 1.35
            step=min(d,speed*dt);nx,nz=a.x+dx/d*step,a.z+dz/d*step
            old=(a.floor,round(a.x/2),round(a.z/2));key=(a.floor,round(nx/2),round(nz/2))
            # Reservations only on shared trunk, doors and crossovers. A bounded
            # yield moves to a passing pocket, avoiding indefinite head-on lock.
            blocker=occupied.get(key)
            shared=7<nz<15
            if shared and blocker and blocker!=a.id and a.blocked<9:
                a.blocked+=dt;self.stats['congestion_seconds']+=dt
                if a.blocked==1:self.emit('yield',f'{a.id} yielding at shared lane',entity=a.id)
                continue
            if a.blocked>=9:
                # Explicit passing bay abstraction; logs do not imply contact physics.
                self.emit('traffic_recovery',f'{a.id} granted priority through passing pocket',entity=a.id)
            if occupied.get(old)==a.id:occupied.pop(old,None)
            occupied[key]=a.id;a.blocked=0;a.x=nx;a.z=nz;a.yaw=math.atan2(dx,dz);a.distance+=step
            a.battery=max(0,a.battery-step*.021);self.stats['energy_kwh']+=step*.00015
            if a.job:
                j=self.jobs[a.job]
                if j.state=='transport':j.floor=a.floor;j.x=a.x;j.z=a.z
            if d<=step+.01:
                a.path.pop(0)
                if not a.path:self.arrived(a)

    def tick_machines(self,dt):
        for i,a in enumerate(self.inspectors):
            m=self.machines[12+i]
            if a.state=='break':
                a.cooldown-=dt
                if a.cooldown<=0:
                    a.state='available';self.inspector_break_due[i]=self.time+600
                    self.emit('inspector_available',f'{a.id} returned to {m.id}',entity=a.id)
            elif m.state=='working':a.state='inspecting';a.job=m.job
            elif self.time>=self.inspector_break_due[i]:
                a.state='break';a.job=None;a.cooldown=45
                self.emit('inspector_break',f'{a.id} on scheduled 45s break; {m.id} holds next lot',entity=a.id)
            else:a.state='available';a.job=None
        for m in self.machines:
            if m.state=='blocked_output' and (not m.output_job or self.jobs[m.output_job].state=='transport'):
                m.output_job=None;m.state='idle'

            if self.config['faults'] and self.time>=m.next_fault and m.state not in ('fault','repair'):
                self.fault(m.id)
            if m.state in ('fault','repair'):m.down+=dt;continue
            if m.state=='working':
                m.busy+=dt;m.remaining-=dt
                self.stats['energy_kwh']+=.0018*dt if m.kind=='machining' else .0007*dt
                if m.remaining<=0:
                    j=self.jobs[m.job];j.holder=None;j.x=m.x;j.z=m.z
                    if m.kind=='inspection' and j.reworks<2 and self.rngs['quality'].random()<.065:
                        j.reworks+=1;self.stats['reworks']+=1;target='machining'
                        self.emit('rework',f'{j.id} dimensional deviation; return to machining','warning',m.id)
                    else:target={'machining':'assembly','assembly':'inspection','inspection':'packaging','packaging':'outbound'}[m.kind]
                    self.new_task(j,target);m.completed+=1;m.job=None;m.output_job=j.id;m.state='blocked_output'
            inspector_ready=m.kind!='inspection' or self.inspectors[0 if m.id=='Q01' else 1].state!='break'
            if m.state=='idle' and self.queues[m.kind] and inspector_ready:
                jid=self.queues[m.kind].popleft();j=self.jobs[jid]
                m.job=jid;j.state='processing';j.holder=m.id;j.x=m.x;j.z=m.z
                m.duration=m.remaining=m.cycle*float(self.rngs['process'].uniform(.85,1.2));m.state='working'
                self.emit('processing',f'{m.id} started {jid} · {m.kind}',entity=m.id)

    def advance(self,target):
        while self.time<target-1e-9:
            dt=min(DT,target-self.time);self.time+=dt
            # Limit release to 160 WIP. Loading bays backpressure inbound demand.
            if self.time>=self.arrival_at:
                if self.stats['created']-self.stats['shipped']<160:self.create_job()
                self.arrival_at=self.time+float(self.rngs['arrivals'].uniform(50,75))/self.config['demand']
            self.tick_lifts(dt);self.tick_agents(dt);self.tick_operators(dt);self.tick_machines(dt)
            for j in self.jobs.values():
                if j.state=='queued' and j.ready_at and self.time>=j.ready_at:
                    j.ready_at=0
                    if j.stage=='warehouse':self.new_task(j,'machining')
                    elif j.stage=='outbound':self.new_task(j,'shipping')
            self.stats['max_wip']=max(self.stats['max_wip'],self.stats['created']-self.stats['shipped'])
            if self.time-self.last_history>=30:self.record_history()

    def record_history(self):
        self.last_history=self.time
        self.history.append({'time':self.time,'elapsed':self.time-self.epoch,'shipped':self.stats['shipped'],
                             'wip':self.stats['created']-self.stats['shipped'],'queue':sum(t.assigned is None for t in self.tasks.values()),
                             'throughput':self.stats['shipped']*3600/max(1,self.time-self.epoch)})

    def metrics(self):
        elapsed=max(1,self.time-self.epoch)
        return {**self.stats,'wip':self.stats['created']-self.stats['shipped'],
                'throughput':self.stats['shipped']*3600/elapsed,
                'on_time_pct':100*self.stats['on_time']/max(1,self.stats['shipped']),
                'mean_lead_time':self.stats['lead_time_total']/max(1,self.stats['shipped']),
                'machine_utilization':100*sum(m.busy for m in self.machines)/(len(self.machines)*elapsed),
                'fleet_utilization':100*sum(a.state not in ('idle','charging') for a in self.agents)/len(self.agents),
                'battery_mean':sum(a.battery for a in self.agents)/len(self.agents),
                'transport_waiting':sum(t.assigned is None for t in self.tasks.values()),
                'distance_m':sum(a.distance for a in self.agents),'active_faults':sum(m.state in ('fault','repair') for m in self.machines)}

    def agent_snapshot(self,a):
        y=7*a.floor
        if a.state=='in_lift':y=next(l.y for l in self.lifts if l.occupant==a.id)
        return {'id':a.id,'kind':a.kind,'floor':a.floor,'x':a.x,'z':a.z,'y':y,'yaw':a.yaw,'state':a.state,
                'battery':a.battery,'job':a.job,'task':a.task,'target':list(a.destination) if a.destination else None,
                'blocked':a.blocked,'distance':a.distance,'repair':a.repair}

    def snapshot(self):
        machines=[{'id':m.id,'kind':m.kind,'floor':m.floor,'x':m.x,'z':m.z,'state':m.state,'job':m.job,
                   'progress':max(0,min(1,1-m.remaining/m.duration)) if m.job else 0,'remaining':max(0,m.remaining),
                   'completed':m.completed,'utilization':m.busy/max(1,self.time-self.epoch),'down':m.down,'repair_by':m.repair_by} for m in self.machines]
        robots=[{'id':m['id'],'kind':'robot','floor':1,'x':m['x'],'z':m['z'],'y':7,'yaw':0,'state':m['state'],
                 'battery':100,'job':m['job'],'task':'assembly','target':None,'progress':m['progress']} for m in machines if m['kind']=='assembly']
        jobs=[asdict(j) for j in self.jobs.values() if j.state!='shipped']
        return {'time':self.time,'elapsed':self.time-self.epoch,'epoch':self.epoch,'seed':self.seed,'config':dict(self.config),
                'metrics':self.metrics(),'agents':[self.agent_snapshot(a) for a in self.agents+self.operators+self.inspectors]+robots,
                'machines':machines,'lifts':[{'id':l.id,'x':l.x,'z':l.z,'floor':l.floor,'y':l.y,'fromFloor':l.from_floor,
                      'toFloor':l.to_floor,'state':l.state,'occupant':l.occupant,'queue':list(l.queue),'trips':l.trips,
                      'remaining':l.remaining} for l in self.lifts],
                'jobs':jobs,'queues':{s:sum(j.stage==s and j.state not in ('processing','shipped','transport') for j in self.jobs.values()) for s in STAGES},
                'buffers':{s:{'capacity':c,'queued':len(self.queues[s]),'merge_occupant':self.merge_owner[s]} for s,c in BUFFER_CAPACITY.items()},
                'events':list(self.events),'total_events':self.sequence,'history':list(self.history),
                'floors':[{'id':i,'y':7*i,'width':80,'depth':55,'label':label} for i,label in enumerate(['Receiving & raw material','Machining & robotic assembly','Quality, packaging & outbound'])],
                'stations':[{'id':s,'floor':p[0],'x':p[1],'z':p[2]} for s,p in STATIONS.items()]}

    def invariant_errors(self):
        errors=[]
        if self.stats['created']!=len(self.jobs):errors.append('created job conservation')
        if self.stats['shipped']!=len(self.finished) or len(set(self.finished))!=len(self.finished):errors.append('unique shipping conservation')
        assigned=[t.assigned for t in self.tasks.values() if t.assigned]
        if len(assigned)!=len(set(assigned)):errors.append('vehicle double assignment')
        holders=[m.job for m in self.machines if m.job]
        if len(holders)!=len(set(holders)):errors.append('machine double job')
        for a in self.agents:
            if not 0<=a.battery<=100:errors.append(f'{a.id} battery bounds')
            if a.floor not in (0,1,2):errors.append(f'{a.id} floor bounds')
            if a.task and a.task not in self.tasks:errors.append(f'{a.id} lost task')
            if a.kind=='forklift' and a.floor!=0:errors.append('forklift floor restriction')
        queues=[a for l in self.lifts for a in l.queue]
        if len(queues)!=len(set(queues)):errors.append('duplicate lift request')
        for stage,capacity in BUFFER_CAPACITY.items():
            if len(self.queues[stage])>capacity:errors.append(stage+' buffer overflow')
        for l in self.lifts:
            if not -1e-6<=l.y<=14.000001:errors.append('lift vertical bounds')
            if l.state=='idle' and l.occupant:errors.append('idle occupied lift')
        return errors


# Policies consume only their declared frozen observations. They are reused by
# the default gateways and validation external policies without private access.
def dispatch_policy(observation, mode='deadline'):
    o=observation.value if hasattr(observation,'value') else observation
    v=np.asarray(o['vehicles']);tasks=np.asarray(o['tasks']);mask=np.asarray(o['action_mask'])
    for i,row in enumerate(v):
        charge=1+MOBILE_COUNT*TASK_SLOTS+i
        if row[3]<28 and mask[charge]:return charge
    best=(math.inf,0)
    for action in np.flatnonzero(mask[1:1+MOBILE_COUNT*TASK_SLOTS])+1:
        i,k=divmod(int(action)-1,TASK_SLOTS);a=v[i];t=tasks[k]
        distance=abs(a[1]-t[2])+abs(a[2]-t[3])+35*abs(a[0]-t[1])
        score=(t[8]-60*t[7]+distance if mode=='deadline' else
               -300*t[7]-t[9]+distance if mode=='priority' else
               distance-t[9]*.08)
        if score<best[0]:best=(float(score),int(action))
    return best[1]


def lift_policy(observation):
    o=observation.value if hasattr(observation,'value') else observation
    best=(math.inf,0)
    for action in np.flatnonzero(np.asarray(o['action_mask'])):
        if not action:continue
        i,k=divmod(int(action)-1,12);r=np.asarray(o['requests'])[i,k];l=np.asarray(o['lifts'])[i]
        score=abs(l[0]-r[1])*7-r[3]-.15*r[4]*30
        if score<best[0]:best=(float(score),int(action))
    return best[1]


def maintenance_policy(observation):
    o=observation.value if hasattr(observation,'value') else observation
    best=(math.inf,0)
    for action in np.flatnonzero(np.asarray(o['action_mask'])):
        if not action:continue
        i,k=divmod(int(action)-1,16);w=o['workers'][i];m=o['machines'][k]
        score=abs(w[1]-m[1])+abs(w[2]-m[2])-40*m[4]-m[5]*.05
        if score<best[0]:best=(float(score),int(action))
    return best[1]


def dispatch_command(world, action):
    if action == 0:
        return {'kind': 'hold'}
    charge_start = 1 + MOBILE_COUNT * TASK_SLOTS
    if action >= charge_start:
        return {'kind': 'charge', 'agent': world.agents[action - charge_start].id}
    vehicle, task = divmod(action - 1, TASK_SLOTS)
    return {'kind': 'assign', 'agent': world.agents[vehicle].id,
            'task': world.task_candidates()[task].id}


def lift_command(world, action):
    if action == 0:
        return None
    lift_index, request = divmod(action - 1, LIFT_SLOTS)
    lift = world.lifts[lift_index]
    return {'lift': lift.id, 'agent': lift.queue[request]}


def maintenance_command(world, action):
    if action == 0:
        return None
    worker, machine = divmod(action - 1, MAINTENANCE_SLOTS)
    return {'worker': world.operators[worker].id, 'machine': world.machines[machine].id}


def advance_dispatch_episode(world, start, stop, dispatch):
    """Apply decisions in [start, stop) and advance to stop, in episode seconds."""
    for second in range(start, stop):
        world.advance(world.epoch + second)
        if second % DECISION_PERIODS['dispatch'] == 0:
            observation = world.dispatch_observation()
            action = dispatch(observation)
            if (isinstance(action, (bool, np.bool_)) or not isinstance(action, (int, np.integer))
                    or not 0 <= action < DISPATCH_N or not observation['action_mask'][action]):
                raise ValueError('Action unavailable in declared action mask')
            world.assign(dispatch_command(world, action))
        if second % DECISION_PERIODS['lift_scheduler'] == 0:
            action = lift_policy(world.lift_observation())
            world.schedule_lift(lift_command(world, action))
        if second % DECISION_PERIODS['maintenance'] == 0:
            action = maintenance_policy(world.maintenance_observation())
            world.repair_assign(maintenance_command(world, action))
    world.advance(world.epoch + stop)


class FactorySession:
    def __init__(self,**kwargs):self.world=Factory(**kwargs);self.time=self.world.time
    def describe(self):
        from simforge.workbench.contracts import SessionContract
        return SessionContract('factory-logistics',{'dispatch':'event','lift_service':'event','repair':'event','control':'event'}, {'telemetry':'signal'},time_quantum=1.)
    def initialize(self,at=0.):
        from simforge.workbench.contracts import Publication
        return (Publication('telemetry',self.world.metrics(),'signal',time=at),)
    def next_boundary(self):return math.floor(self.time+1e-8)+1.
    def acceptance_time(self,requested):return requested
    def advance_to(self,target):
        self.world.advance(target);self.time=target
        return ()
    def react(self,at,batch):
        self.time=self.world.time=at
        for packet in batch:
            if packet.port=='dispatch':self.world.assign(packet.value)
            elif packet.port=='lift_service':self.world.schedule_lift(packet.value)
            elif packet.port=='repair':self.world.repair_assign(packet.value)
            elif packet.port=='control':self.control(packet.value)
        return ()
    def control(self,value):
        kind=value['kind'];v=value.get('value')
        if kind=='restart':
            opts=v or {};seed=int(opts.get('seed',self.world.seed))
            self.world=Factory(seed=seed,demand=opts.get('demand',self.world.config['demand']),
                dispatch=opts.get('dispatch',self.world.config['dispatch']),faults=opts.get('faults',self.world.config['faults']),epoch=self.time)
        elif kind=='inject_fault':self.world.fault(v)
        elif kind in ('demand','dispatch','faults'):
            self.world.config[kind]=v;self.world.emit('control',f'{kind} set to {v}',entity='factory')
        else:raise ValueError('Unknown factory control')
    def inspect(self,binding=None):return self.world.snapshot()
    def close(self):pass


def build_world(seed=42,demand=1.,dispatch='deadline',faults=True,external=None,rng_factory=None):
    from simforge.research.build import BuiltSimulation, MetricSource, MetricSample
    from simforge.workbench.contracts import Publication, Stamp
    from simforge.workbench.decisions import DecisionGateway, PreparedDecision
    from simforge.workbench.entities import Entity, Aspect, Control
    from simforge.workbench.ports import PortSpec
    from simforge.workbench.runtime import Coordinator

    owner=FactorySession(seed=seed,demand=demand,dispatch=dispatch,faults=faults,rng_factory=rng_factory)
    runtime=Coordinator(capture_diagnostics=False);runtime.add_session('factory',owner)
    policies={'dispatch':lambda observation:dispatch_policy(observation,owner.world.config['dispatch']),
              'lift_scheduler':lift_policy,'maintenance':maintenance_policy}
    observations={'dispatch':lambda:owner.world.dispatch_observation(),
                  'lift_scheduler':lambda:owner.world.lift_observation(),
                  'maintenance':lambda:owner.world.maintenance_observation()}
    ports={'dispatch':'dispatch','lift_scheduler':'lift_service','maintenance':'repair'}
    counts={'dispatch':DISPATCH_N,'lift_scheduler':LIFT_N,'maintenance':MAINT_N}
    commands={'dispatch':dispatch_command,'lift_scheduler':lift_command,'maintenance':maintenance_command}
    def prepare_for(cid,action,request):
        if isinstance(action,(bool,np.bool_)) or not isinstance(action,(int,np.integer)):raise ValueError('Action must be an integer')
        action=int(action);obs=request.observation
        if not 0<=action<counts[cid] or not obs['action_mask'][action]:raise ValueError('Action unavailable in declared action mask')
        payload=commands[cid](owner.world,action)
        return PreparedDecision((Publication('command',payload,'event'),),accepted_action=action)
    gateways={}
    for cid,policy in policies.items():
        gateway=DecisionGateway(cid,outputs={'command':'event'},observe=lambda _,cid=cid:observations[cid](),
            prepare=lambda action,request,cid=cid:prepare_for(cid,action,request),
            policy=lambda request,policy=policy:policy(request.observation),external=external==cid,period=DECISION_PERIODS[cid])
        gateways[cid]=gateway;runtime.add_session(cid,gateway)
        runtime.bind(cid+'.command',cid,'command',spec=PortSpec(kind='event',schema={'title':cid.replace('_',' ').title()+' decision','description':'A validated assignment applied by the factory owner.'}))
        runtime.bind('factory.'+ports[cid],'factory',ports[cid]);runtime.connect(cid+'.command','factory.'+ports[cid])
    runtime.bind('factory.telemetry','factory','telemetry')
    runtime.bind('factory.control','factory','control')
    # All controls route to one event port and are decoded by native owner.
    controls={}
    schemas={
      'demand':{'type':'number','minimum':.25,'maximum':3},
      'dispatch':{'type':'string','enum':['deadline','priority','nearest']},
      'faults':{'type':'boolean'},'inject_fault':{'type':'string'},
      'restart':{'type':'object','properties':{'seed':{'type':'integer','minimum':0,'maximum':2147483647},'demand':{'type':'number','minimum':.25,'maximum':3},'dispatch':{'type':'string','enum':['deadline','priority','nearest']},'faults':{'type':'boolean'}},'additionalProperties':False}}
    # Controls have distinct conversion sessions to keep schema-native values
    # usable through /api/entity instead of requiring bespoke UI payload shapes.
    for kind,schema in schemas.items():
        relay=ControlRelay(kind);name='control_'+kind;runtime.add_session(name,relay)
        runtime.bind(name+'.request',name,'request');runtime.bind(name+'.command',name,'command');runtime.connect(name+'.command','factory.control')
        controls[kind]=Control(name+'.request',kind.replace('_',' ').title(),schema=schema)
    runtime.register_entity('factory',Entity('Asteria factory',{'operations':Aspect('factory')},controls))
    for f,label in enumerate(['Receiving and raw material','Machining and assembly','Quality and outbound']):
        runtime.register_entity(f'floor_{f}',Entity(label,{'state':Aspect('factory',('floors',f))}))
    metric_ids=['shipped','on_time','late','reworks','faults','repairs','transfers','lift_trips','charging_sessions','congestion_seconds','energy_kwh','distance_m','wip','merge_transfers','buffer_wait_seconds']
    metrics={mid:MetricSource(read=lambda mid=mid:MetricSample(float(owner.world.metrics()[mid]),owner.time,Stamp(owner.time))) for mid in metric_ids}
    return BuiltSimulation(runtime,gateways,metrics=metrics,observations=observations,
        outcomes=lambda runtime,pending:{'shipped':owner.world.stats['shipped'],'invariant_errors':owner.world.invariant_errors()},
        metadata={'owner':owner})


class ControlRelay:
    def __init__(self,kind):self.kind=kind;self.time=0.
    def describe(self):
        from simforge.workbench.contracts import SessionContract
        return SessionContract('operator-control',{'request':'event'},{'command':'event'})
    def initialize(self,at=0.):self.time=at;return ()
    def next_boundary(self):return None
    def acceptance_time(self,requested):return requested
    def advance_to(self,target):self.time=target;return ()
    def react(self,at,batch):
        from simforge.workbench.contracts import Publication
        self.time=at;return tuple(Publication('command',{'kind':self.kind,'value':p.value},'event') for p in batch)
    def inspect(self,binding=None):return {'control':self.kind}
    def close(self):pass


def build():return build_world().runtime

def build_research(context:BuildContext):
    from simforge.research.specs import ResearchSpec
    options=ResearchSpec.from_dict(json.loads((ROOT/'research.json').read_text())).episode.validate_options(dict(context.options))
    return build_world(seed=context.seed,demand=options.get('demand',1.),dispatch=options.get('dispatch','deadline'),
                       faults=options.get('faults',True),external=context.component_id,rng_factory=context.rng)
