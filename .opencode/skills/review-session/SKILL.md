---
name: review-session
description: Periodic review of the live battery and climate optimizers - check how they did, rank what to improve, fix it and carry the fix through release, deploy and live verification. Use when the owner asks how the optimizers are doing or what to improve.
---

## Purpose

The owner improves the models continuously: from time to time they ask how the battery and climate optimizers
are doing, and the session fixes what went wrong or can be better. Each period of real data shows the next
weakness. Open threads carry over between sessions in
[`docs/planning/review-followups.md`](../../../docs/planning/review-followups.md), not in agent memory: anything
that must survive the session goes in the repository.

## 1. Status check

Start with the open threads in `docs/planning/review-followups.md`. Then run the same set every time so the
results compare:

- `just pull-store`, then `battery-optimizer shadow-report` and `battery-optimizer climate-shadow-report` with
  the deployed config: the base `/app/config/*.yaml` read from the running pod plus the
  `battery-optimizer-config` configmap overrides (namespace `battery-optimizer`).
- `hack/day_ahead_kpis.py`, plus comfort and heat-pump energy from Prometheus.
- The pod's `/status` and `/metrics` (port 8080) and its logs for errors, fallbacks and rejected refits.

## 2. Report and rank

Rank the improvements by expected gain. Explain them in plain words with a simple diagram when it helps: the
owner found a dense technical write-up hard to follow. Back each claim with a number from the data or a replay
on recorded data.

## 3. Fix, release, deploy, verify

Once the owner agrees on the fixes, carry them through without asking at each step:

1. One PR per fix, with tests and the component records (`AGENTS.md` rules). New fixes ship **on** in the code
   default and `config/service.yaml`; the config switch is only the rollback (safety rules excepted: never a
   `live` actuation default, never a wider HA write path).
2. Wait for CI, squash-merge.
3. Cut the release with the [release skill](../release/SKILL.md).
4. Deploy: validate the deployed overrides against the new image (release skill), then a homelab PR bumping the
   image tag and digest in `apps/battery-optimizer/values.yaml`. Use a separate worktree of the homelab clone:
   the owner may have uncommitted changes in it. Merge it; Argo CD syncs.
5. Verify live: the rollout finished, the pod is running the new version with no restarts, the logs show no
   errors, and the new behaviour shows in `/status` or `/metrics`.
6. Record the deploy date in the regime log and component pages (a small docs PR).
7. Update `docs/planning/review-followups.md`: close what is done, add what to check next time.

Stop and ask only for something destructive, a widening of the HA write path, or a red CI that needs a
decision. Report the results at the end, in plain words.
