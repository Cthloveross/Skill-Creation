# SkillsBench NoSkill

From the repository root, use the environment installed by `make setup` to evaluate one task.

```bash
.venv/bin/python baselines/skillsbench/no-skill/run.py \
  --run-id control-001 --task 3d-scan-calc --env-file key.env
```

The entry uses the shared SkillsBench configuration and its fresh Docker evaluator. Pass `--config` to use a prepared local configuration. The command writes `config.yaml` and `run.json` to `results/skillsbench/no-skill/control-001/`. The evaluation reports and journal are in its `evaluation/` subdirectory. Use a fresh run ID for each attempt.

The pinned Codex entry resolves tools from the user cache under `~/.cache/skill-creation/tools/`. The cache root follows `XDG_CACHE_HOME` when set, and `PINNED_CODEX_DIR` can specify a different install.

Run `make smoke` from the repository root to check the entry and result format with an offline fixture.
