# SkillsBench skill evolution

`skillsbench.yaml` is the shared SkillsBench v8 configuration. The dedicated prompts are in `prompts/`, and the Generator prompt is shared with τ-Knowledge. Current acquisition sets `require_sufficiency_proof: false`: the Analyzer returns only an action and document scores with reasons, then chooses when to freeze. The host keeps the configured top five within the base capacity. Historical configurations and requests retain their original protocol.

The configuration retains the original relative resource names for compatibility with sealed retrieval catalogs. Execution is provided by the shared `r2sp` CLI. The [Qwen experiment](../../../experiments/skillsbench-qwen38/README.md) overrides the shared model and task matrix and retrieves whole documents; its current plan is 20 tasks × 5 conditions.

See the [dataset guide](../../../datasets/skillsbench/README.md), [historical result index](../../../results/skillsbench/skill-evolution/INDEX.md) and [independent NoSkill control](../no-skill/README.md).
