"""every: rule 1 (one same change, every time, explains every failing run), else today.
 combo_run:   rule 1, else rule 2 per run (repairs the failure when changed once; rarest first).
 combo_batch: rule 1, else rule 2 only for lines eligible in EVERY failing run, one shared order (mean activity share), else today."""
import os,sys,json,collections
from pathlib import Path
from multiprocessing import Pool
S=Path(os.environ['WAVEROOT_EXP']); sys.path[:0]=[str(Path(__file__).parent),os.getcwd()]
import once as O
from docs.track_b_ranking import c4,repair
M=('today','every','combo_run','combo_batch')
def an(d):
    d,j,rep,pl,(tg,ch)=c4.analyzed(d); ok={}
    if O.small(d)[4] is None:
        n=O.D.count; ok={p:len(n[p])/(O.last+1) for p in O.OKS}; r=object.__new__(repair.Replay); r.drivers=O.D.r.drivers; tg={**tg,**{p:r.target_of(p) for p in ok}}
    return d,j,rep,pl,(tg,ch),ok
def sc(a):
    rows,m=a
    if m in('today','every'): return c4.score([r[:5] for r in rows],m)
    base=[r[:5] for r in rows]; sh=set.intersection(*(r[4][1] for r in rows)) if len(rows)>1 else set()
    if any(c.place in r[3] for r in rows for c in sh): return c4.score(base,'every')
    allin=set.intersection(*(set(r[5]) for r in rows)); mean={p:sum(r[5][p] for r in rows)/len(rows) for p in allin}; new=[]
    for d,j,rep,_,t,ok in rows:
        src=ok if m=='combo_run' else mean
        new.append((d,j,rep,dict(src),t))
    return c4.score(new,'run')
if __name__=='__main__':
    caps=sorted(d for w in sys.argv[1:] for d in (S.parent/w/'caps').iterdir() if (d/'in.json').exists())
    with Pool(9) as p:
        rows=p.map(an,caps,chunksize=1); by=collections.defaultdict(list)
        for r in rows: by[r[1]['label']].append(r)
        kept={k:v for k,v in sorted(by.items()) if len(v)>1}; f=p.map(sc,[(v,m) for v in kept.values() for m in M],chunksize=2)
    T={k:dict(zip(M,f[i*4:i*4+4])) for i,k in enumerate(kept)}; json.dump(T,open(S/f'combo_{"_".join(sys.argv[1:])}.json','w'))
    G=collections.defaultdict(list)
    for k in T: q=k.split('.'); G[f'{q[0]} {q[2]}' if q[0] in('mut','two') else k].append(k)
    G['ALL']=list(T)
    for g,ks in G.items(): print(f'{g:24}{len(ks):4} bugs | '+' | '.join(f"{m}: C4 {sum(T[k][m]['C4'] for k in ks)} true {sum(T[k][m]['true'] for k in ks)}/{sum(T[k][m]['runs'] for k in ks)}" for m in M))
    for m in M[1:]: print(m,'C4 lost',[k for k in T if T[k]['today']['C4'] and not T[k][m]['C4']],'\n   fewer true',[(k,T[k]['today']['true'],T[k][m]['true']) for k in T if T[k][m]['true']<T[k]['today']['true']])
    for m in M: print(m,'C4 passes',sum(T[k][m]['C4'] for k in T),'never right among passes',sum(T[k][m]['C4'] and not T[k][m]['true'] for k in T),'| both C4 and true line first in most runs',sum(T[k][m]['C4'] and T[k][m]['true']*2>T[k][m]['runs'] for k in T))
