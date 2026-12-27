"""RULE (fixed before any result was seen):
 eligible place = changing it during ONE execution (one clock cycle, or one whole run of at most WINDOW
 consecutive cycles in which it is active; one result bit, or its condition), within the last WINDOW cycles, makes every golden output match up to and including the first failure.
 Order: eligible places by how many cycles they were active before the failure, fewest first;
 ties by today's order. Everything else keeps today's order after them."""
import os,sys,time,json,re,collections
from pathlib import Path
from multiprocessing import Pool
S=Path(os.environ['WAVEROOT_EXP']); sys.path[:0]=[str(Path(__file__).parent),os.getcwd()]
from diffsim import *
from docs.track_b_ranking import repair
from src.causal import fourstate as fs, SliceOptions, analyze_failure
from src.causal.ast_graph import build_design_graph
from src.waveform import VcdWaveformProvider, parse_vcd
WINDOW=40
class Once(Diff):
    def after(self,n,e,B):
        """An unmodeled register after edge e, when nothing its process does has changed."""
        base=self.get(n,e,SETTLED)
        if n not in B: return base
        own=[z for z in self.trails[(n,e,BEFORE)] if isinstance(z,tuple)]
        if all(z[1] is None for z in own): return B[n]
        return base if any(z[1] is not None and z[2] and all(v is Tri.TRUE for v in z[0]) for z in own) else self.x(n)
    def calibrate(self,last):
        super().calibrate(last); self.count=collections.defaultdict(set); self.live=collections.defaultdict(set)
        for n,d in self.r.drivers.items():
            for e in range(last+1):
                look=lambda m:self.get(m,e,BEFORE if self.seq[n] else SETTLED)
                at=(lambda ln:self.as_of(n,ln,look,None,e)) if n in self.ordered else (lambda ln:look)
                for a in d.assigns:
                    ok=True
                    for g in a.guards:
                        if g.kind in (ir.GuardKind.IF,ir.GuardKind.TERNARY) and g.span is not None:
                            q=(place_of(g.span),None); self.count[q[0]].add(e); self.live[e].add(q)
                        if ir.evaluate_guard(g,at(g.span.line if g.span else a.span.line)) is Tri.FALSE: ok=False; break
                    if ok and a.span:
                        self.count[place_of(a.span)].add(e); self.live[e].add((place_of(a.span),a.rhs.width))
    def one(self,place,bit,e0,want,phase,last):
        """bit: int, None for the condition, 'x' to ask only whether the value matters."""
        roots=set(self.changed(Change(place,0 if bit is not None else None))); S={}
        c=Change(place,bit); E={e0} if isinstance(e0,int) else set(e0); end=max(E)
        for e in range(min(E),last+1):
            rb=roots if e-1 in E else set(); B=self.comb(e,BEFORE,S,{r for r in rb if not self.seq[r]},c) if (S or rb) else {}
            if phase is BEFORE:
                v=self.compare(B,want.get(e,{}),e,BEFORE)
                if v!='ok': return v
            now={r for r in roots if self.seq[r]} if e in E else set(); nxt={}
            hit={f for n in B for f in self.fan.get(n,()) if self.seq[f]}|{n for n in S if self.seq[n]}|now
            look=lambda m:B[m] if m in B else self.get(m,e,BEFORE)
            for n in hit:
                new=self.settle(n,self.drive(n,look,look(n),c if n in now else None,e),e,SETTLED) if n in self.r.drivers else self.after(n,e,B) if self.same(n,e,BEFORE,look) else self.x(n)
                if new!=self.get(n,e,SETTLED): nxt[n]=new
            S=nxt; cr={r for r in roots if not self.seq[r]} if e in E else set()
            C=self.comb(e,SETTLED,S,cr,c) if (S or cr) else {}
            if phase is SETTLED:
                v=self.compare(C,want.get(e,{}),e,SETTLED)
                if v!='ok': return v
            if e>end and not S: # the change died out: the failure is unchanged
                if e<last: return 'no'
        return 'ok'
# Let a Change carry bit 'x': the whole written value becomes unknown.
_ev=ir.evaluate
def run(self,name,look,old,change,edge,fired):
    if change is None or change.bit!='x': return Replay.run(self,name,look,old,change,edge,fired)
    width=self.design.signals[name].width; bits=old.bits if old is not None else 'x'*width
    for a in self.drivers[name].assigns:
        t=fs.tri_and(*[ir.evaluate_guard(g,look) for g in a.guards])
        if t is Tri.FALSE: continue
        v=ir.evaluate(a.rhs,look).bits
        if place_of(a.span)==change.place: v='x'*len(v)
        new=v[-width:] if a.full_write else bits[:a.written[0]]+v[-a.written[1]:]+bits[a.written[0]+a.written[1]:]
        bits=new if t is Tri.TRUE else ''.join(p if p==q else 'x' for p,q in zip(bits,new))
    return Vec(bits)
class R2(Replay): run=run
def events(last):
    lo=max(0,last-WINDOW); ev=[(p,w,e) for e in range(lo,last+1) for p,w in D.live[e]]
    by=collections.defaultdict(set)
    for e in range(last+1):
        for q in D.live[e]: by[q].add(e)
    for (p,w),es in by.items():
        run=[]
        for e in range(max(es),min(es)-2,-1):
            if e in es: run.append(e); continue
            if 1<len(run)<=WINDOW and run[0]>=lo: ev.append((p,w,tuple(reversed(run))))
            run=[]
    return ev
def test(a):
    place,w,e0=a
    try:
        if w is None: return place,D.one(place,None,e0,want,ph,last)
        if D.one(place,'x',e0,want,ph,last)=='no': return place,'no'
        vs={D.one(place,b,e0,want,ph,last) for b in range(w)}
        return place,'ok' if 'ok' in vs else 'unknown' if 'unknown' in vs else 'no'
    except Abstain: return place,'unknown'
def test_place(evs):
    out='no'
    for a in evs:
        _,w,e0=a
        try:
            if w is None: rs=iter([D.one(a[0],None,e0,want,ph,last)])
            elif D.one(a[0],'x',e0,want,ph,last)=='no': continue
            else: rs=(D.one(a[0],b,e0,want,ph,last) for b in range(w))
            for r in rs:
                if r=='ok': return a[0],'ok'
                if r=='unknown': out='unknown'
        except Abstain: out='unknown'
    return a[0],out
def rankings(suspects,oks):
    today=[(s.location.line,s.location.end_line) for s in suspects if s.location]
    pos={p:i for i,p in reversed(list(enumerate(today)))}
    front=sorted(oks,key=lambda p:(len(D.count[p]),pos.get(p,1<<30),p))
    return today,front+[p for p in today if p not in oks],front
def rank(order,truth): return next((i for i,p in enumerate(order,1) if any(p[0]<=t<=p[1] and p[1]-p[0]<8 for t in truth)),None)
def small(d):
    global D,want,ph,last
    t0=time.time(); j,p,f,src,o=repair.load(d); ds=[s for s in src if '/rtl/' in str(s)] or src
    g=build_design_graph(ds,root=Path(j['root'])); r=repair.Replay(g,p,j['trace_scope'])
    ph,rec=repair.golden_values(src[0],j['schedule'],j['trace_scope']); want=repair.on_edges(r,rec,j['reset_path'].rsplit('.',1)[1],j['reset_active'])
    last=(f.observation.time_ps-5000)//10000
    D=Once(g,p,j['trace_scope'],[5000+10000*i for i in range(last+2)]); D.r.__class__=R2; D.calibrate(last)
    bad=[e for e in want if e<=last and D.compare({},want[e],e,ph)!='ok']
    if bad!=[last]: return j['label'],d.name,None,None,'golden/trace mismatch',0,0
    ev=events(last)
    global OKS
    v=[test(x) for x in ev]; oks=OKS={p for p,x in v if x=='ok'}
    rep=analyze_failure(f,p,src,root=Path(j['root']),options=o)
    truth=({int(n) for n in j['label'].split('.')[4].split('+')} if j['label'].startswith(('mut.','two.')) else next(v for k,v in repair.TRUTH.items() if j['label'].startswith(k)))
    a,b,fr=rankings(rep.suspects,oks); return j['label'],d.name,rank(a,truth),rank(b,truth),None,len(fr),time.time()-t0
if __name__=='__main__':
    if sys.argv[1]=='small':
        caps=[d for w in sys.argv[2:] for d in sorted((S.parent/w/'caps').iterdir()) if (d/'in.json').exists()]
        with Pool(9) as p: res=p.map(small,caps,chunksize=1)
        by=collections.defaultdict(list)
        for r in res: q=r[0].split('.'); by['.'.join([q[0],q[2]]) if q[0] in('mut','two') else r[0]].append(r)
        for k,rs in sorted(by.items()): print(f"{k:28} runs {len(rs):4} | first: today {sum(r[2]==1 for r in rs):4} new {sum(r[3]==1 for r in rs):4} | top 3: today {sum((r[2] or 99)<=3 for r in rs):4} new {sum((r[3] or 99)<=3 for r in rs):4} | skipped {sum(r[4] is not None for r in rs)}")
        json.dump(res,open(S/f'{"_".join(sys.argv[2:])}.json','w')); sys.exit()
    TRUE={'bug_01_branch_bgeu_signed':1260,'bug_02_axi_wvalid_held':2781,'bug_03_alu_slt_unsigned':1262}
    ALU={f'picorv32_core.alu_{n}':[f'picorv32_core.{r}' for r in('reg_op1','reg_op2','instr_sub','instr_sra','instr_srai')] for n in('add_sub','eq','lts','ltu','shl','shr')}
    bug=sys.argv[1]; FAIL={'bug_01_branch_bgeu_signed':6740000,'bug_02_axi_wvalid_held':300000,'bug_03_alu_slt_unsigned':5360000}[bug]
    from src.waveform.options import WaveformOptions, run_comparison
    T=time.time(); run_=S/'runs'/bug; rtl=run_/'src/rtl/picorv32.v'; sc='picorv32_axi'
    p=VcdWaveformProvider(parse_vcd((run_/'dump.vcd').read_text(),unnamed_root='TOP')); cov=p.get_coverage(); times=list(p.get_clock_edges(sc+'.clk',cov.start_ps,cov.end_ps))
    last=times.index(FAIL); times=times[:last+2]; ph=SETTLED
    g=[json.loads(x) for x in (S/'runs/golden_axi.jsonl').read_text().splitlines()][1:]; g={r['cycle_index']:r['values'] for r in g if r['epoch']==0}
    want={}; k=0
    for e in range(last+1):
        if p.get_value_at(sc+'.resetn',times[e],phase=BEFORE).bits=='1': want[e]=g[k]; k+=1
    d=build_design_graph([rtl],root=rtl.parent.parent,top=sc); D=Once(d,p,sc,times,ALU,list(g[0])); D.r.__class__=R2; D.calibrate(last); tc=time.time()-T
    print('evaluated in statement order:',{n.split('.')[-1]:'matches trace' if n in D.r.drivers else D.why.get(n,'outside cone')[:110] for n in D.ordered},'still unmodeled in cone:',sorted(x.split('.')[-1] for x in set(D.bad)&D.cone),flush=True)
    ev=events(last); T=time.time()
    with Pool(int(sys.argv[2])) as pool: 
        gs=collections.defaultdict(list)
        for a in reversed(ev): gs[(a[0],a[1] is None)].append(a)
        v=pool.map(test_place,gs.values(),chunksize=1)
    tj=time.time()-T; oks={q for q,x in v if x=='ok'}; unk={q for q,x in v if x=='unknown'}-oks
    x=run_comparison(WaveformOptions(trace=run_/'dump.vcd',golden=S/'runs/golden_axi.jsonl',unnamed_root='TOP')).failure
    rep=analyze_failure(x,p,[rtl],root=rtl.parent.parent,top=sc,options=SliceOptions(trace_scope=sc,reset_path=sc+'.resetn',reset_active='0',max_suspects=None,include_waveform=False))
    a,b,fr=rankings(rep.suspects,oks); t=TRUE[bug]
    print(f'## {bug}: prepare {tc:.0f}s, {len(ev)} events judged in {tj:.0f}s; eligible {len(fr)}, undecided places {len(unk)}; true line eligible {any(q[0]<=t<=q[1] for q in oks)}, undecided {any(q[0]<=t<=q[1] for q in unk)}; RANK today {rank(a,{t})} -> new {rank(b,{t})}')
    print('   first 12:',[(q[0],len(D.count[q])) for q in fr[:12]],'true line active',len(D.count[(t,t)]))
