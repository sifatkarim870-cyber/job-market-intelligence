# Skill extraction validation report (P3.6)

- **As of:** 2026-12-29
- **Method:** skills-level precision/recall over a deterministic 200-job sample (smallest job_id with skills); gold = vocabulary/alias mention in title+description+required+preferred text (automated proxy, not human labels)

## Cardinality
| metric | value |
|---|---:|
| jobs_with_skills | 440,105 |
| links | 2,129,196 |
| skills_used | 521 |
| total_jobs | 867,596 |
| vocabulary | 524 |

## Requirement split
| type | links |
|---|---:|
| required | 2,129,196 |

## Confidence tiers
| tier | links |
|---|---:|
| high | 2,129,196 |

## Sample precision / recall (skills level)
| metric | value |
|---|---:|
| jobs | 200 |
| TP | 1023 |
| FP | 29 |
| FN | 1553 |
| precision | 0.9724 |
| recall | 0.3971 |
| f1 | 0.5639 |

## Purity checks (must be 0)
| check | violations |
|---|---:|
| bad_conf | 0 |
| bad_req | 0 |
| bad_tier | 0 |
