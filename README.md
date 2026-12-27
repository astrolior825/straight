# Straight

A lightweight local tool for executing explicitly approved Codex CLI tasks in order. The Main PM owns design, task decomposition, approval, and final acceptance.

## Baseline

Version: v0.1.0 (development)

CR-01 provides project documentation and input/result contracts only. There is no CLI execution or GUI yet.

## Requirements

Python 3.12 and Git are the intended local environment. CR-01 uses only the Python standard library.

## Run tests

From the repository root:

```sh
python3 -m unittest discover -s tests -v
```

## Contracts

`contracts.py` validates batch manifests and task results. The result JSON schema is at `schemas/result.schema.json`. See DESIGN.md for field semantics, trust boundaries, and the roadmap. See PROGRESS.md for verification evidence.

The schema is designed for Codex structured output. Actual CLI compatibility remains to be tested in CR-02.
