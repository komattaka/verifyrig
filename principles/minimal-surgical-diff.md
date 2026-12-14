---
type: principle
id: minimal-surgical-diff
read_when: "During any code edit or review"
enforcement: soft
title: "Minimal, Surgical Diffs (Less, but Better)"
audience: [execution, verifier]
---

# Principle: Minimal, Surgical Diffs (Less, but Better)

Small, focused diffs are easier to review, less likely to cause parallel merge conflicts, and safer to revert.

- Edit only what the active task and declared `Write Scope` justify.
- Reuse existing project helpers, types, and abstractions before adding new layers.
- Do not mix formatting-only sweeps, unrelated refactors, or uncommitted scratch files into a feature or bugfix commit.
- Run [clean-diff](../skills/clean-diff/SKILL.md) before shipping to strip dead helpers, speculative fallbacks, and AI-slop boilerplate.
- When promoting workflow rules, prefer `Skill (On-demand) -> Script (deterministic) -> Subagent -> Adapter/Hook -> Always-on text`; any Always-on addition must trim equal or greater redundant text.
