# Contributing to ImmichMerge <!-- omit from toc -->

Issues are welcome from people and from AI agents.
Only a collaborator opens a pull request, per [GOVERNANCE.md "PR Review Etiquette"][governance-pr-review].
People and AI agents are held to the same bar, and the guidance below applies to both.
The sections for agents add what an agent most often gets wrong.

This project is itself built mostly by an AI coding agent under a human maintainer, as the [README][readme-built] explains.
So agent contributions are expected, and they are judged on whether they are correct, verified, and honest about both.

## Table of Contents <!-- omit from toc -->

- [Before You Start](#before-you-start)
- [Writing an Issue](#writing-an-issue)
  - [Guidance for AI Agents Writing an Issue](#guidance-for-ai-agents-writing-an-issue)
- [Writing a Pull Request](#writing-a-pull-request)
  - [Guidance for AI Agents Writing a Pull Request](#guidance-for-ai-agents-writing-a-pull-request)
- [Data You Must Never Post](#data-you-must-never-post)

## Before You Start

- Read the [README][readme] for what the tool does, and the [architecture document][architecture] for how and why.
- Read the [domain knowledge][domain] document for the research behind the face, orientation, and duplicate matching.
- An agent also reads [AGENTS.md][agents] and the files it points to, which hold the code style and workflow rules.
- Search the open and closed issues first, since the question may already have an answer.

## Writing an Issue

A good issue is one problem, stated so the maintainer can reproduce it.

- **One problem per issue.** Two unrelated problems are two issues.
- **The versions.** The ImmichMerge version or image tag, and the Immich server version.
- **What you did, what you expected, and what happened.** Give the exact steps, and paste the exact error text rather than describing it.
- **The relevant log lines**, with every secret and personal detail removed, per [Data You Must Never Post](#data-you-must-never-post).
- **A feature request states the problem first.** Say what you are trying to do and why the tool falls short, before proposing a design.

### Guidance for AI Agents Writing an Issue

- **Say that an agent wrote it.** Name the agent and say which person asked for the issue.
- **Reproduce before you file.** File only what you observed, and include the command and its output that show it.
- **Cite the code.** Point at the file and line on the current `develop` branch, not at a stale checkout.
- **Separate fact from inference.** Mark anything you did not verify as unverified, rather than stating it as fact.
- **Cite Immich behavior to its source.** A claim about Immich's API or jobs names the Immich version and the source file or document it comes from.
- **Do not bulk-file.** File one issue per root cause, never one per symptom, and never a batch of speculative findings.
- **Keep it short.** State the problem, the evidence, and the impact, then stop.

## Writing a Pull Request

- **Target `develop`.** Every change reaches `main` through `develop`.
- **Keep it focused.** One change per pull request, with no unrelated reformatting or renaming.
- **Link the issue it resolves**, or explain the problem in the description where there is none.
- **Run the gates locally first.** In the repository root, run `uv run ruff format --check`, `uv run ruff check`, `uv run mypy`, and `uv run pytest`. The Python type check CI runs is mypy, while pyright runs only in the editor through Pylance. In `frontend/`, run `npm ci`, then `npm run lint`, `npm run typecheck`, `npm test -- --run`, and `npm run build`. Then run `frontend/e2e/run.sh --no-large`, the Playwright gate the CI frontend job enforces, which needs Docker.
- **Add or update tests** for every behavior the change adds or fixes.
- **Say how you verified it.** State what you ran and what you observed, beyond the gates passing.
- **Answer every review comment**, with a fix or with the evidence for declining it.

The maintainer decides what merges.
A green build is necessary, and it is not by itself enough.

### Guidance for AI Agents Writing a Pull Request

- **Say that an agent wrote it.** Name the agent in the description, and name the person responsible for the change.
- **A person reviews an outside contributor's change before it opens.** Outside means anyone but the maintainer. Such a contributor's agent opens a pull request only once that person has read the change and stands behind it. The maintainer's own agents skip this step.
- **Follow the repository's rules, not your defaults.** [AGENTS.md][agents] and the files it points to set the code style, the comment style, and the workflow.
- **Never test against a live Immich library.** Use the stub server, the test fixtures, or a disposable copy of a library, since the tool can merge people.
- **Report verification honestly.** State which checks ran and which did not, and never describe an unrun check as passing.
- **Never weaken a gate to pass it.** Do not loosen a type checker, skip a test, or delete a guard to make a check green.
- **Do not change what you were not asked to change.** Leave unrelated files, dependencies, and workflows alone.
- **Hand a problem back when your attempts stop converging**, with what you tried, rather than pushing guesses.

## Data You Must Never Post

Issues, pull requests, logs, screenshots, and test fixtures are public.
Never include any of the following in them:

- API keys, database URLs, passwords, or any other secret.
- Host names, domains, or addresses of a real installation.
- Names of real people, or photos and face crops of them.
- Details of a real photo library, such as file paths or album names.

Use constructed examples instead, such as `immich-server` and `example.invalid`.

<!-- Links -->

[agents]: ./AGENTS.md
[architecture]: ./ARCHITECTURE.md
[domain]: ./DOMAIN.md
[governance-pr-review]: ./GOVERNANCE.md#pr-review-etiquette
[readme]: ./README.md
[readme-built]: ./README.md#how-this-project-is-built
