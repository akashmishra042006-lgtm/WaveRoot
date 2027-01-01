import os,sys,time
from pathlib import Path
from multiprocessing import Pool
sys.path.insert(0,os.path.dirname(__file__))
from diffsim import *
from docs.track_b_ranking import repair
from src.causal.ast_graph import build_design_graph
def f(d):
    t=time.perf_counter(); j,_,_,why=repair.explain(d); t1=time.perf_counter()-t
    if why: return d.name,None,0,0,0
    old={(c.place,c.bit) for c in repair.CHANGES}
    j,p,fail,src,_=repair.load(d)
    ds=[s for s in src if '/rtl/' in str(s)] or src
    t=time.perf_counter(); g=build_design_graph(ds,root=Path(j['root'])); r=repair.Replay(g,p,j['trace_scope'])
    ph,rec=repair.golden_values(src[0],j['schedule'],j['trace_scope']); want=repair.on_edges(r,rec,j['reset_path'].rsplit('.',1)[1],j['reset_active'])
    D=Diff(g,p,j['trace_scope'],[5000+10000*i for i in range(r.edges)]); D.calibrate(r.edges-1)
    v={(c.place,c.bit):D.judge(c,want,ph,r.edges-1)[0] for c in r.changes()}
    return d.name,{k for k,x in v.items() if x=='ok'}==old,t1,time.perf_counter()-t,sum(x=='unknown' for x in v.values()),len(D.bad),len(old)
if __name__=='__main__':
    S=Path(os.environ['WAVEROOT_EXP']).parent; caps=[d for w in('ranking','mut4') for d in sorted((S/w/'caps').iterdir())][::3]
    with Pool(9) as p: r=[x for x in p.map(f,caps) if x[1] is not None]
    print(len(r),'runs; same answer in',sum(x[1] for x in r),'; runs with an explaining change',sum(x[6]>0 for x in r),'; unknown verdicts',sum(x[4] for x in r))
    print('seconds, original',round(sum(x[2] for x in r),1),'incremental',round(sum(x[3] for x in r),1)); print([x for x in r if not x[1]][:5])
