import os,json,hashlib,collections,sys
from pathlib import Path
S=Path(os.environ['WAVEROOT_EXP']).parent
def rows(w):
    h=collections.defaultdict(set)
    for f in (S/w/'caps').glob('*/in.json'):
        j=json.loads(f.read_text()); c=next(p for p in Path(j['sources'][0]).parents if (p/'manifest.json').exists()); m=json.loads((c/'manifest.json').read_text())
        h[c.name].add(hashlib.sha256('\n'.join(l for l in (c/m['schedules'][j['schedule']]['stim']).read_text().splitlines() if not l.startswith('#')).encode()).hexdigest())
    return h
new=rows(sys.argv[1]); old=[rows(w) for w in sys.argv[2:]]
for c in sorted(new): print(c,len(new[c]),'distinct schedules, seen before:',len(new[c]&set().union(*(o[c] for o in old))))
