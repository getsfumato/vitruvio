# vitruvio-bench

Synthetic corpora with known ground truth, and a recall/latency harness.

Part of the [vitruvio](https://github.com/getsfumato/vitruvio) monorepo. See the repository root
for the architecture, the development loop, and the documentation.

## Graded retrieval on a private brain

Keep the judgement file outside the repository. Use one JSON object per line with a query,
language direction and positive grades by canonical block ID. Grade 3 means a direct answer,
2 means a partial answer and 1 means useful context. Omit irrelevant IDs.

```json
{"query":"¿Cuánto tarda un paquete en llegar?","direction":"es-en","grades":{"block-id":3,"related-id":1}}
```

Run each candidate on the same pinned brain revision and query set. In the following example
`brain` is the open SDK brain and `search(configuration, query)` returns ranked block IDs.
Use a fresh process for each candidate and run location. Only share aggregate results,
since exception messages can contain private queries.

```python
import json
from collections import defaultdict
from vitruvio.bench import Corpus, Judgement
from vitruvio.bench.harness import measure

groups = defaultdict(list)
with open("judgements.jsonl", encoding="utf-8") as source:
    for line in source:
        row = json.loads(line)
        direction = row["direction"]
        groups[direction].append(Judgement.graded(row["query"], direction, row["grades"]))

for direction, cases in groups.items():
    report = measure(Corpus(brain, cases), search, "planner").as_dict()
    report.pop("failures")
    print(direction, report)
```

Recall and mean reciprocal rank count any positive grade as a hit. nDCG uses
exponential gain and counts each block once. Compare failure counts alongside latency
and quality because unsuccessful requests are excluded from the averages.
