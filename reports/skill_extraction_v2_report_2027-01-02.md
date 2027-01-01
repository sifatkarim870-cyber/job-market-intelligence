# Skill extraction v2 report (2027-01-02)

Automated proxy gold (mention-based, not human labels). Per-tier metrics = each tier's match set vs the full gold set.

| configuration | precision | recall | F1 |
|---|---|---|---|
| v1_live_rows | 0.948 | 0.465 | 0.624 |
| v1_inprocess | 0.974 | 0.450 | 0.616 |
| v2_full | 0.974 | 0.453 | 0.618 |

## v2_full tier metrics
| tier | links | precision | recall | F1 |
|---|---|---|---|---|
| high | 291 | 0.962 | 0.131 | 0.230 |
| medium | 706 | 0.979 | 0.322 | 0.485 |
| low | 0 | - | - | - |
| unknown | 0 | - | - | - |

## Distribution (v2_full)
- requirement split: {'required': 944, 'preferred': 53}
- tier histogram: {'high': 291, 'medium': 706, 'low': 0, 'unknown': 0}