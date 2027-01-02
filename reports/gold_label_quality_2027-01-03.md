# Gold label quality report (2027-01-03)

Two-pass AI labelling on the 200-skill gold sample: quick/truncated pass 1 (900-char previews) vs careful full-text pass A. Agreement is only 67.5% item-level (kappa 0.644), mainly because pass 1 systematically MISSED explicit requirements in posting tails (communication +30, attention to detail +15, driving license +11, organization +11, problem solving +9, time management +7...). Metrics computed against the pass-A gold differ materially from the pass-1 gold (precision 0.482 vs 0.319, recall 0.518 vs 0.597, F1 0.499 vs 0.416) -- the pass-1 numbers were artifacts of the truncated gold, confirming a human-style review pass was required.

## Agreement (quick/truncated vs full-text pass)
* item-level agreement rate: **0.675** (135/200)
* Cohen's kappa (skill presence): **0.6439** (pos_agreement 0.9916)
* union Jaccard: **0.8021**
* items: pass1-empty -> passA-added **18**; both-nonempty-differ **47**

Top skills added by full-text pass: communication (+30), attention to detail (+15), driving license (+11), organization (+11), problem solving (+9), time management (+7), leadership (+6), negotiation (+6), customer service (+4), quantity surveying (+3)

## Metrics vs the two gold versions
| gold | precision | recall | F1 |
|---|---|---|---|
| quick/truncated (pass 1) | 0.319 | 0.597 | 0.416 |
| full-text (pass A) | 0.482 | 0.518 | 0.499 |

## Human review needed
**89 items** are flagged for review (low/medium confidence or quick-vs-full disagreement):

`skills-0002`, `skills-0004`, `skills-0006`, `skills-0007`, `skills-0008`, `skills-0013`, `skills-0020`, `skills-0025`, `skills-0031`, `skills-0036`, `skills-0038`, `skills-0040`  
`skills-0041`, `skills-0046`, `skills-0048`, `skills-0053`, `skills-0054`, `skills-0056`, `skills-0059`, `skills-0060`, `skills-0065`, `skills-0067`, `skills-0070`, `skills-0071`  
`skills-0076`, `skills-0077`, `skills-0080`, `skills-0081`, `skills-0083`, `skills-0085`, `skills-0086`, `skills-0087`, `skills-0088`, `skills-0091`, `skills-0092`, `skills-0093`  
`skills-0094`, `skills-0095`, `skills-0098`, `skills-0099`, `skills-0100`, `skills-0103`, `skills-0108`, `skills-0112`, `skills-0113`, `skills-0114`, `skills-0117`, `skills-0122`  
`skills-0126`, `skills-0131`, `skills-0135`, `skills-0136`, `skills-0138`, `skills-0140`, `skills-0141`, `skills-0144`, `skills-0145`, `skills-0146`, `skills-0148`, `skills-0149`  
`skills-0151`, `skills-0153`, `skills-0154`, `skills-0157`, `skills-0158`, `skills-0159`, `skills-0161`, `skills-0162`, `skills-0163`, `skills-0164`, `skills-0165`, `skills-0166`  
`skills-0173`, `skills-0176`, `skills-0177`, `skills-0179`, `skills-0180`, `skills-0181`, `skills-0182`, `skills-0183`, `skills-0185`, `skills-0187`, `skills-0189`, `skills-0191`  
`skills-0193`, `skills-0194`, `skills-0195`, `skills-0198`, `skills-0200`  

These are AI labels, not independent human gold.