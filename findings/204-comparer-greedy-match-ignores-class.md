# FINDING-204: bbox/segment comparers match items without regard to class, giving false disagreements and false gold failures

**Severity:** low-medium. Agreeing labelers can be reported as "disagreeing", which sends the pair to admin disputes. The same comparer scores gold, so a trial worker whose answer matches the gold item for item can still fail the gold and be set to `trial_failed` permanently.

**Precondition:** within one label set, two items of *different* classes must overlap heavily: for bbox, an IoU between them of roughly ≥ 0.8; for segments, roughly ≥ 0.6. Only then can a cross-class similarity beat both same-class similarities. Examples are overlapping animals (cow/calf), nested boxes, and overlapping behaviour segments. The handoff (review-consensus.md) documents greedy matching but does not mention class-blind stealing.

**Contract violated:** behavior.md §4 step 6 (gold pass/fail and double-label `agreed` decided by the project comparer), §12 (`bbox_iou` `{"iou_min":0.9}`, `segment_overlap` `{"overlap_min":0.8}`). The module's own stated rule (`corpus/core/consensus/comparers.py` lines 111-113) is: agreed iff equal count, every item matched, every matched pair sim ≥ min and same label. A class-consistent one-to-one matching that satisfies this rule exists, but the code reports `agreed=False`.

**Where:** `corpus/core/consensus/comparers.py`:
- `_greedy_match` (86-106) pairs items by descending geometric similarity only (`_iou` / `_tiou` ignore `cls` / `label`).
- `_matched_compare` (109-123) then rejects the pairing if any matched pair has different labels.

So a slightly higher cross-class overlap "steals" the match.

**Failure scenario:** A = {cow at x=0, calf at x=1.5} and B = {cow at x=1, calf at x=3}, all 100×100. Same-class IoUs are 0.980 (cow) and 0.970 (calf), both ≥ 0.9, so this should agree. Cross-class IoU(A.calf, B.cow) = 0.9803 is the largest, so greedy pairs calf↔cow first, the labels differ, and the result is `agreed=False`.

**Reproduction (CONFIRMED by running):**
```python
from corpus.core.consensus.comparers import get_comparer
A={'boxes':[{'x':0,'y':0,'w':100,'h':100,'cls':'cow'},{'x':1.5,'y':0,'w':100,'h':100,'cls':'calf'}]}
B={'boxes':[{'x':1,'y':0,'w':100,'h':100,'cls':'cow'},{'x':3,'y':0,'w':100,'h':100,'cls':'calf'}]}
get_comparer('bbox_iou').compare(A, B, {})          # -> (0.9659, False); expected agreed=True
a={'segments':[{'start_ms':0,'end_ms':1000,'label':'graze'},{'start_ms':15,'end_ms':1015,'label':'walk'}]}
b={'segments':[{'start_ms':10,'end_ms':1010,'label':'graze'},{'start_ms':30,'end_ms':1030,'label':'walk'}]}
get_comparer('segment_overlap').compare(a, b, {})   # -> (0.9659, False); expected agreed=True
```
In the engine this becomes: double_label → both tasks `disputed` + 2 disputes (`corpus/core/tasks/engine.py` 520-526). For gold → `disputed` + `GoldScored{passed:false}`, and the ladder sets `trial_failed`.

**Suggested fix direction:** match within each class only. Either set the similarity to 0 for pairs with different labels before matching, or run the matching per label group. Then apply the threshold and count rules. Keep the symmetric canonical ordering. Bump the comparer `version` (stored as `name@version` in `consensus_pairs.comparer`).


## Fixed in 5a1cdcf
Class-aware matching in bbox/segment comparers (comparer version 2); regression + permutation-invariance tests.
