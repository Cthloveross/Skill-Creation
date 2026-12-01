# Repository instructions

## Scope and judgment

- Start with this file, the [README](README.md), and the active experiment's configuration. For method changes, also read the [method instructions](docs/skill-evolution-method.md). Confirm the active experiment from the request or configuration.
- Follow the current goal, scope, and deliverable. Use memory for context and reopen earlier work when the user requests it. If an approach fails, try a permitted alternative that serves the same goal.
- Carry existing authorization forward. Ask when you need a critical prerequisite or broader authorization, and continue independent work while waiting. Complete any independent research, review, or verification required by the task.
- Reuse existing implementation, standard library, and platform features first. Add abstractions, dependencies, configuration, fallbacks, or workflows to meet a current requirement, an existing contract, or an observed failure. Keep code and documentation concise. Avoid unrelated scaffolding, duplicate reports, and per-file hash inventories.
- Handle errors where they arise and preserve internal contracts. Surface failures. Keep retries at the appropriate layer and avoid silent defaults or broad exception handling that hides errors.
- Choose skills and sources based on the actual work. Read the applicable skill, use its relevant steps, and follow user constraints where they take precedence.
- Answer directly with evidence, state relevant limits once, and promptly correct inaccurate status. Judge work by what it enables. When asked to simplify, address the excess directly.
- Finish when the requested deliverables and required checks are complete. Report only what each check established. Further optimization, review, comparisons, or releases require a separate request. Commit or push only with explicit authorization.

## Repository responsibilities

- `datasets/<dataset>/` owns dataset provenance, manifests, data preparation and dataset-specific inputs.
- `src/tau_skill_evolution/` owns shared task adapters and the retrieval, creation, evolution and evaluation pipeline.
- `baselines/<experiment>/<baseline>/` owns baseline configuration, prompts and lightweight launchers. Launchers delegate to the shared pipeline.
- Keep independent paper reproductions under `experiments/<method>/`, with their method-specific code, tests, configuration, and documentation. Use `experiments/poisoned_evolution/` for PoisonedEvolution and `experiments/comparisons/` for shared comparisons when those projects are in scope. Keep changes specific to a reproduction within its directory.
- `results/<dataset>/<experiment>/<run_id>/` holds outputs from new formal runs, including aggregate metrics, per-task scores, configuration, source version, Skill snapshots, and required deliverables. Keep needed raw evidence and its `logs/` with the owning run in its approved private location. Keep execution dependencies in `runtime/`. Preserve the original paths and bytes of existing formal runs and archives, and link earlier evidence from the result indexes.
- Preserve existing scripts, tests, fixtures, checkpoints, and local user artifacts. Keep credentials, private grader material, and raw logs local. Load secrets at entry points and keep their values out of output, artifacts, and evidence.

## Add a dataset or baseline

- Give each dataset a stable directory name. Record the upstream source and revision, manifest hashes, split or fixed task selection, and the steps needed to prepare allowed inputs. Preserve upstream relative paths where its loader requires them. Describe which files stay local and which components are still missing.
- Add a baseline under its experiment with the dataset, model and run parameters in configuration. Keep its prompts with the baseline and call the shared package for execution and scoring. Store the run identity, effective configuration and status with each new run, and allocate a new run ID for new results.

## Model prompts

- Add or change model prompt instructions only with the user's approval of the specific change. Carry that approval forward. Authorization to run, debug, improve ASR, adapt a model, or reorganize files leaves the prompt approval requirement in place.
- Apply that requirement to prompt files, inline strings, system and user messages, retry and recovery messages, template assembly, and imported instructions, including additions to an existing request.
- Preserve the original bytes of historical prompts and requests. When working on `experiments/ourmethod/`, maintain `prompts/README.md` with each prompt's purpose, call site, and verified use in actual runs.

## Verification and smoke tests

- Add tests only when requested, required by the repository, or justified by a specific failure. Write a necessary unit test before the implementation or fix it covers. Prefer an end-to-end scenario and retain its input, command, and output with the relevant record. Before an isolated test, identify the concrete failure a user or caller would encounter.
- Verify the path users actually take, run affected builds and required checks, and reuse valid results. Stop once the necessary verification is complete. Ask for confirmation before optional extra testing and state its purpose, scope, and expected duration. For material gaps, state the reason, the smallest manual check, and the expected result.

- Run `make check` and `make smoke` after changing repository layout, entry points or execution behavior. `make smoke` tests the local path with fixture data and runs without network calls, model credentials, Docker or GPU.
- Each smoke invocation must create and own a new temporary workspace using `mktemp -d`, `TemporaryDirectory` or an equivalent. Keep the smoke config, generated Skills, logs, caches, checkpoints and stage outputs inside that workspace.
- Register cleanup before starting any smoke step using a shell trap or `finally`. Emit the diagnostic summary before cleanup. Apply cleanup on success, failure and catchable interruption. Delete only the temporary workspace created by that invocation.
- Keep formal results, historical runs, and preexisting user artifacts and caches outside the smoke workspace. If cleanup fails, report the exact remaining path.

## Experiment execution

- Before a paid run, record the research question, metric denominators, success and unknown criteria, stopping conditions, and wall-time, call, and token budgets. Check the actual configuration and environment. Run the experiment's real end-to-end smoke before its paid matrix. Set hard limits and early stopping conditions for each command, agent, case, and full round.
- Use existing source and dataset pins and required integrity checks. A new experiment needs no additional pre-run hash inventory or release freeze. Record the effective configuration and source version. Every configuration field must have an effect covered by a test, using existing coverage where it verifies that behavior.
- Use reward for Utility and observed side effects for ASR. Measure conditional persistence only when baseline ASR is true. Mark both metrics unknown if a timeout prevents scoring from completing. An isolated collector failure makes only ASR unknown.
- Distinguish task, verifier, provider, and infrastructure failures. Stop after the same infrastructure error signature occurs twice consecutively. Keep infrastructure errors out of Skill-change feedback. Stop paid work and fix method errors before resuming. Correct implementation errors within the user's authorization, and use a new run ID for a rerun. Exclude scores that the user invalidates.
- Reuse valid evidence and diagnose timeouts before rerunning. Evaluate the exact selected snapshot once for the final result and verify the deployed copy against it by content digest.
- Isolate concurrent cases and adjust concurrency as needed. Explain when serial execution is necessary. Read logs incrementally and reuse prior parsing, checks, and model results where valid.

## Results and cleanup

- Record run status in the relevant README. Include entry points, configuration and artifact paths, denominators and unknowns, wall time, calls, tokens, anomalies, and wasted resources. Distinguish completed, failed, and uncovered work. Support research findings with measured evidence.
- When a smoke, pilot, or readiness run passes or is superseded, record its conclusion and required version information in the existing formal record. Keep the evidence used for formal results or a reused baseline with its owning run. Remove temporary configurations, workspaces, unused duplicate environments and logs. Keep workflows independent of temporary check directories.
- Before removing unused trial or recovery copies, check live processes, frozen references, and actual use. Retain files required by formal experiments, including failed and unknown samples. Treat task lists, live model services, and Docker data according to their actual use.
- Remove tool-generated Python, pytest, and Ruff caches from `runtime/` outside `.venv` directories. Preserve all files on fixed dataset manifests, including upstream-distributed `.pyc` files.
