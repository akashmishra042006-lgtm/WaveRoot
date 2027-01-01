"""Same change semantics as repair.py, but recomputes only what differs from the trace.

Verdict of a change over a window: 'ok' (all golden values match), 'no', or
'unknown' (the change reaches a signal that is not modeled; it becomes x).
"""
import os,sys,heapq
sys.path.insert(0,os.getcwd())
from docs.track_b_ranking.repair import Replay,Change,Abstain,place_of,BEFORE,SETTLED
from src.causal import expr as ir
from src.causal.fourstate import Vec,Tri
from src.causal import fourstate as fs
from src.contracts import EdgeType

def memo_by_id(f):
    seen={}
    def g(x):
        k=id(x)
        if k not in seen: seen[k]=(f(x),x)
        return seen[k][0]
    return g
ir.signals_of,ir.is_supported=memo_by_id(ir.signals_of),memo_by_id(ir.is_supported)

def reads(d):
    out=set()
    for a in d.assigns:
        out|=set(ir.signals_of(a.rhs))
        for g in a.guards:
            for o in ir.guard_operands(g): out|=set(ir.signals_of(o))
        for o in a.index_operands: out|=set(ir.signals_of(o))
    return out

class Diff:
    def __init__(self,design,provider,scope,times,extra_reads={},outputs=None):
        self.design,self.times,self.scope,self.provider=design,times,scope,provider
        self.r=object.__new__(Replay); self.r.design=design; self.r.drivers={}
        self.bad={}
        for n,ds in design.drivers.items():
            if len(ds)!=1 or ds[0].unsupported or ds[0].intermediate: self.bad[n]=ds
            else: self.r.drivers[n]=ds[0]
        self.ordered={}
        for n,ds in list(self.bad.items()):
            if len(ds)==1 and ds[0].assigns and ds[0].edge_type is EdgeType.SEQUENTIAL and all(a.span and not a.index_operands and (a.full_write or a.written) for a in ds[0].assigns):
                self.ordered[n]=ds[0]
        for n in list(self.ordered):
            if any(m not in self.ordered for m in self.ordered[n].intermediate): del self.ordered[n]
        self.base={}
        self.seq={n:any(x.edge_type is EdgeType.SEQUENTIAL for x in ds) for n,ds in design.drivers.items()}
        self.rd={n:set().union(*(reads(x) for x in ds))|set(extra_reads.get(n,())) for n,ds in design.drivers.items()}
        for n,x in self.ordered.items():
            for m in x.intermediate: self.rd[n]=self.rd[n]|self.rd[m]
        self.fan={}
        for n,rs in self.rd.items():
            for x in rs: self.fan.setdefault(x,[]).append(n)
        # Only signals that can reach a compared output matter.
        self.cone=set(outputs or design.drivers); todo=list(self.cone)
        while todo:
            for x in self.rd.get(todo.pop(),()):
                if x not in self.cone: self.cone.add(x); todo.append(x)
        self.fan={x:[n for n in ns if n in self.cone] for x,ns in self.fan.items()}
        self.r.drivers={n:d for n,d in self.r.drivers.items() if n in self.cone}
        self.rank={}
        def rank(n,path=()):
            if n not in self.rank:
                self.rank[n]=0
                self.rank[n]=1+max([rank(x) for x in self.rd[n] if x in self.rd and not self.seq[x]],default=0)
            return self.rank[n]
        for n in design.drivers:
            if not self.seq[n]: rank(n)
        self.trails={}; self.known={}   # (signal, edge, phase) -> value the model leaves x but the trace records
        self.active={}  # (signal, edge, phase) -> places of its assignments that may run
    def settle(self,n,new,e,p):
        """Where the model says x with or without the change (an 'bx assignment), keep the traced bit."""
        k=self.known.get((n,e,p))
        if k is None or 'x' not in new.bits: return new
        mine,seen=k
        return Vec(''.join(s if a=='x'==b else a for a,b,s in zip(new.bits,mine,seen)))
    def as_of(self,n,line,look,c,e):
        '''Lookup as seen by a statement of n's process at this source line.'''
        hid=self.ordered[n].intermediate; memo={}
        def f(m):
            if m not in hid: return look(m)
            if m not in memo: memo[m]=self.orun(m,look,look(m),c,e,line)
            return memo[m]
        return f
    def orun(self,n,look,old,c,e,upto=None):
        w=self.design.signals[n].width; bits=old.bits if old is not None else 'x'*w
        for a in self.ordered[n].assigns:
            if upto is not None and a.span.line>=upto: break
            ts=[]
            for g in a.guards:
                t=ir.evaluate_guard(g,self.as_of(n,g.span.line if g.span else a.span.line,look,c,e))
                if c is not None and c.bit is None and g.span is not None and place_of(g.span)==c.place: t=fs.tri_not(t)
                ts.append(t)
            t=fs.tri_and(*ts)
            if t is Tri.FALSE: continue
            v=ir.evaluate(a.rhs,self.as_of(n,a.span.line,look,c,e)).bits
            if c is not None and place_of(a.span)==c.place:
                if c.bit=='x': v='x'*len(v)
                elif c.bit is not None and c.bit<len(v):
                    i=len(v)-1-c.bit; v=v[:i]+{'0':'1','1':'0'}.get(v[i],v[i])+v[i+1:]
            new=v[-w:] if a.full_write else bits[:a.written[0]]+v[-a.written[1]:]+bits[a.written[0]+a.written[1]:]
            bits=new if t is Tri.TRUE else ''.join(p if p==q else 'x' for p,q in zip(bits,new))
        return Vec(bits)
    def drive(self,n,look,old,c,e):
        return self.orun(n,look,old,c,e) if n in self.ordered else self.r.run(n,look,old,c,e,None)
    def get(self,n,e,p):
        k=(n,e,p)
        if k not in self.base:
            self.base[k]=None
            try: self.base[k]=Vec(self.provider.get_value_at(f'{self.scope}.{n}',self.times[e],phase=p).bits)
            except Exception:
                if n in self.r.drivers and not self.seq[n]:
                    self.base[k]=self.r.run(n,lambda m:self.get(m,e,p),None,None,e,None)
        return self.base[k]
    def calibrate(self,last):
        """Drop every driver that does not reproduce the trace on its own."""
        self.why={}
        # Registers the trace does not record (memory cells) are simulated, as repair.py does.
        hidden=[n for n in self.r.drivers if self.seq[n] and self.get(n,0,BEFORE) is None]
        for n in hidden: self.base[(n,0,BEFORE)]=self.x(n)
        for e in range(last+1):
            new={n:self.r.run(n,lambda m:self.get(m,e,BEFORE),self.get(n,e,BEFORE),None,e,None) for n in hidden}
            for n,v in new.items(): self.base[(n,e,SETTLED)]=self.base[(n,e+1,BEFORE)]=v
        for n in self.ordered:
            if n in self.cone: self.r.drivers[n]=self.ordered[n]; self.bad.pop(n)
        for n in list(self.r.drivers):
            try:
                for e in range(last+1):
                    for p in ((SETTLED,) if self.seq[n] else (BEFORE,SETTLED)):
                        look=(lambda m:self.get(m,e,BEFORE)) if self.seq[n] else (lambda m:self.get(m,e,p)); at=(lambda ln:self.as_of(n,ln,look,None,e)) if n in self.ordered else (lambda ln:look)
                        got=self.drive(n,look,self.get(n,e,BEFORE) if self.seq[n] else None,None,e)
                        want=self.get(n,e,p)
                        self.active[(n,e,p)]={place_of(a.span) for a in self.r.drivers[n].assigns if a.span and not any(ir.evaluate_guard(g,at(g.span.line if g.span else a.span.line)) is Tri.FALSE for g in a.guards)}
                        if want is not None and 'x' in got.bits and 'x' not in want.bits and all(a in ('x',b) for a,b in zip(got.bits,want.bits)):
                            self.known[(n,e,p)]=(got.bits,want.bits); continue
                        if want is None or got.bits!=want.bits: raise Abstain(f'edge {e} {p.value} {got.bits} vs trace {want and want.bits}')
            except Abstain as w: self.why[n]=str(w)
        for n in self.why: self.bad[n]=self.design.drivers[n]; del self.r.drivers[n]
    def changed(self,c):
        def hit(d): return any((c.bit is not None and place_of(a.span)==c.place) or (c.bit is None and any(g.span is not None and place_of(g.span)==c.place for g in a.guards)) for a in d.assigns)
        return [n for n,d in self.r.drivers.items() if hit(d) or (n in self.ordered and any(hit(self.ordered[m]) for m in d.intermediate))]
    def trail(self,n,look,seen=()):
        """What every assignment behind an unmodeled signal does: conditions and values, in order.
        Equal trails mean an equal result, whatever the order inside the process does."""
        out=[]
        for d in self.design.drivers[n]:
            if not d.assigns: return None
            hid=set(d.intermediate); hide=lambda m:None if m in hid else look(m)
            def val(x):
                rs=ir.signals_of(x)
                if hid.isdisjoint(rs): return ir.evaluate(x,look).bits
                return tuple(v and v.bits for v in (hide(m) for m in rs))  # cannot compute it: compare all it reads
            for a in d.assigns:
                vs=[]
                for g in a.guards:
                    ops=ir.guard_operands(g)
                    vs.append(ir.evaluate_guard(g,look) if all(hid.isdisjoint(ir.signals_of(o)) for o in ops) else tuple(map(val,ops)))
                    if vs[-1] is Tri.FALSE: break
                off=bool(vs) and vs[-1] is Tri.FALSE
                out.append((tuple(vs),None if off else (val(a.rhs),*map(val,a.index_operands)),a.full_write))
            for m in d.intermediate:
                if m not in seen and m!=n:
                    t=self.trail(m,look,(*seen,n,m)); 
                    if t is None: return None
                    out.append(t)
        return out
    def same(self,n,e,p,look):
        k=(n,e,p)
        if k not in self.trails: self.trails[k]=self.trail(n,lambda m:self.get(m,e,p))
        return self.trails[k] is not None and self.trails[k]==self.trail(n,look)
    def x(self,n): return Vec('x'*self.design.signals[n].width)
    def comb(self,e,p,D,roots,c):
        D=dict(D); steps=0; queued=set(); heap=[]
        def push(n):
            if n not in queued: queued.add(n); heapq.heappush(heap,(self.rank[n],n))
        for r in roots:
            if not self.seq[r]: push(r)
        for n in D:
            for f in self.fan.get(n,()):
                if not self.seq[f]: push(f)
        look=lambda m:D[m] if m in D else self.get(m,e,p)
        while heap:
            _,n=heapq.heappop(heap); queued.discard(n); steps+=1
            if steps>3000: raise Abstain('combinational loop')
            b=self.get(n,e,p); old=D.get(n,b)
            if n in self.r.drivers: new=self.settle(n,self.r.run(n,look,None,c if n in roots else None,e,None),e,p)
            else: new=self.x(n) if self.rd[n]&D.keys() and not self.same(n,e,p,look) else b
            if new!=old:
                if b is not None and new==b: D.pop(n,None)
                else: D[n]=new
                for f in self.fan.get(n,()):
                    if not self.seq[f]: push(f)
        return D
    def judge(self,c,want,phase,last):
        """Stops at the first output that is wrong or unknown: neither can become 'ok'."""
        roots=set(self.changed(c)); S={}
        if not roots: return 'no',0
        idle=lambda e:c.bit is not None and not S and not any(c.place in self.active[(r,e,p)] for r in roots for p in ((SETTLED,) if self.seq[r] else (BEFORE,SETTLED)))
        for e in range(last+1):
            if idle(e):
                v=self.compare({},want.get(e,{}),e,phase)
                if v!='ok': return v,e
                continue
            B=self.comb(e,BEFORE,S,roots,c)
            if phase is BEFORE:
                v=self.compare(B,want.get(e,{}),e,BEFORE)
                if v!='ok': return v,e
            nxt={}
            hit={f for n in B for f in self.fan.get(n,()) if self.seq[f]}|{n for n in S if self.seq[n]}|{r for r in roots if self.seq[r]}
            look=lambda m:B[m] if m in B else self.get(m,e,BEFORE)
            for n in hit:
                new=self.settle(n,self.drive(n,look,look(n),c if n in roots else None,e),e,SETTLED) if n in self.r.drivers else self.x(n)
                if new!=self.get(n,e,SETTLED): nxt[n]=new
            S=nxt
            if phase is SETTLED:
                v=self.compare(self.comb(e,SETTLED,S,roots,c),want.get(e,{}),e,SETTLED)
                if v!='ok': return v,e
        return 'ok',last
    def compare(self,D,want,e,p):
        out='ok'
        for n,bits in want.items():
            got=D[n] if n in D else self.get(n,e,p)
            if got is None: out='unknown'; continue
            if got.bits!=bits:
                if any(a!=b and a!='x' for a,b in zip(got.bits,bits)): return 'no'
                out='unknown'
        return out
