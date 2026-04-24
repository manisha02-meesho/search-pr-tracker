# Search PR Tracker – Availability-Based Capacity Assignment

This document describes the **capacity-based reviewer assignment** logic for the Search PR Tracker, replacing the simple FREE/ASSIGNED model from the Ranking team.

---

## Why Capacity-Based?

**Current Ranking system:**
- FREE → can take 1 PR
- ASSIGNED → blocked (no more PRs)

**Problem:** An SDE3 reviewing 1 PR is blocked from taking more, even though seniors can typically handle multiple concurrent reviews.

**With capacity:** SDE3 with capacity 4 and current_load 1 = still available for 3 more PRs.

---

## Role → Capacity Mapping

| Role | Capacity |
|------|----------|
| SDE1 | 2 |
| SDE2 | 3 |
| SDE3 | 4 |

Senior engineers get higher capacity (more context, faster reviews).

```python
ROLE_CAPACITY = {
    "SDE1": 2,
    "SDE2": 3,
    "SDE3": 4,
}
```

---

## Engineer Sheet Extension

Extend `engg_info_l1` / `engg_info_l2` (or Search-specific equivalent) with:

| Engineer | Role | Capacity | Current_Load |
|----------|------|----------|--------------|
| alice@   | SDE1 | 2        | 1            |
| bob@     | SDE2 | 3        | 0            |
| charlie@ | SDE3 | 4        | 2            |

**Rules:**
- **Capacity** → max concurrent PR reviews (can be stored or derived from Role)
- **Current_Load** → number of PRs currently assigned to this reviewer
- **Availability** = `current_load < capacity` (computed dynamically; no need for FREE/ASSIGNED column)

---

## Assignment Logic

### Step 1 — Find available reviewers

```python
available_reviewers = [
    r for r in reviewers
    if r.current_load < r.capacity
]
```

### Step 2 — Pick reviewer with lowest load

```python
selected = min(
    available_reviewers,
    key=lambda r: r.current_load
)
```

This naturally balances work.

### Optional — Tie-break with round-robin

If multiple reviewers have the same load, use round-robin to pick the next:

1. Filter reviewers with `load < capacity`
2. Sort by `current_load` (ascending)
3. If tie → use round-robin order

---

## When Assigning a Reviewer

- **Increment load:** `reviewer.current_load += 1`
- Update the sheet
- When `current_load == capacity`, that reviewer won't receive new PRs until load decreases

---

## When Review Completes or Declines

- **Decrement load:** `reviewer.current_load -= 1`
- Update the sheet
- Reviewer becomes eligible again when `current_load < capacity`

---

## Example Scenario

| Engineer | Role | Capacity | Current Load |
|----------|------|----------|--------------|
| Alice    | SDE1 | 2        | 2            |
| Bob      | SDE2 | 3        | 1            |
| Carl     | SDE3 | 4        | 1            |

**Available:** Bob (1 < 3), Carl (1 < 4)

**Remaining capacity:** Bob → 2, Carl → 3

**Assign:** Carl (lowest load, or if tie use round-robin)

---

## Minimal Upgrade for Search PR Tracker

1. Add columns to engineer sheet: **Role**, **Capacity**, **Current_Load**
2. Replace FREE/ASSIGNED checks with `current_load < capacity`
3. On assign: increment `current_load` in sheet
4. On complete or decline: decrement `current_load` in sheet
5. Assignment: filter by capacity, pick lowest load, optionally round-robin on tie

---

## Future: Expertise-Aware Load Balancing

A possible next step: pick reviewers who have worked on the code being changed (e.g. from git history or service ownership). This would combine capacity with expertise matching.
