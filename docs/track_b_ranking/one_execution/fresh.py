"""Run mutants.py with a schedule seed that really depends on the namespace (SHA-256 of the whole string)."""
import os,sys,inspect,hashlib
sys.path.insert(0,os.getcwd())
from benchmarks.regression_suite import generate
src=inspect.getsource(generate.generate_schedule); old='int.from_bytes(f"{NAMESPACE}/{case.case_id}/{index}".encode(), "big") % (2**32)'
assert src.count(old)==1
exec(src.replace(old,'int.from_bytes(__import__("hashlib").sha256(f"{NAMESPACE}/{case.case_id}/{index}".encode()).digest()[:4], "big")'),generate.__dict__)
if __name__=="__main__": import runpy; sys.argv[0]='mutants'; runpy.run_module('docs.track_b_ranking.mutants',run_name='__main__')
