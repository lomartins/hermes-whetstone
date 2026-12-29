"""Run from repository root: PYTHONPATH=. python tests/memory/timing.py.

End-to-end, same 400 queries in both modes, alternating order. Nearest-rank
percentiles include the SQLite log commit, not graph construction or warmup.
"""
import json
import math
import os
from pathlib import Path
import random
import tempfile
import time

from whetstone.memory import Memory


def main():
    rng = random.Random(173)
    edit = dict(actor='benchmark',reason='synthetic')
    with tempfile.TemporaryDirectory() as tmp, Memory(Path(tmp)/'graph') as graph:
        ids = [graph.add_node('fact',f'Beacon{i}',f'Group{i%100} material{i%43} sample',**edit) for i in range(10000)]
        for i,src in enumerate(ids):
            for offset in rng.sample(range(1,len(ids)),5):
                graph.link(src,ids[(i+offset)%len(ids)],'near',**edit)
        counts = graph.stats()
        assert (counts['nodes'],counts['edges'])==(10000,50000)
        timings = {'fts':[],'graph':[]}
        load = os.getloadavg()
        for j in range(420):
            i = rng.randrange(len(ids))
            q = (f'Beacon{i}',f'Beacon{i} material{i%43}',f'Group{i%100} material{i%43}',f'Group{i%100}')[j%4]
            modes = ('graph','fts') if j%2 else ('fts','graph')
            for mode in modes:
                start = time.perf_counter_ns()
                graph.recall(q,mode=mode)
                ms = (time.perf_counter_ns()-start)/1e6
                if j>=20:
                    timings[mode].append(ms)
        print(json.dumps({'counts':counts,'logical_cpus':os.cpu_count(),'load_before':load,'load_after':os.getloadavg(),
                          'samples_per_mode':400,'ms':{mode:{f'p{p}':round(sorted(v)[math.ceil(len(v)*p/100)-1],3)
                            for p in (50,95,99)} for mode,v in timings.items()}},indent=2))


if __name__=='__main__':
    main()
