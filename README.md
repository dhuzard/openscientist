# OpenScientist

An autonomous AI scientist that generates and tests hypotheses from scientific data. Give it a research question and, optionally, data files; it explores the data, searches the literature, runs analyses and writes a report of its findings.

- **Live site:** [www.openscientist.io](https://www.openscientist.io)
- **Documentation:** [docs.openscientist.io](https://docs.openscientist.io)
- **Paper:** [Nature Medicine](https://www.nature.com/articles/s41591-026-04808-6)

## Features in this fork

- **Research plans** — Enable OSAI in admin settings, then use **New → Work with OSAI** to draft a plan, review it and launch its runs. Dependent runs receive earlier reports. [OSAI guide](docs/OSAI.md)
- **MCP administration** — Register, edit and disable server entries and discover the tools a server advertises from the admin panel.
- **Skill Creator** — Open **Skills → Create skill** to draft, validate, review and export a skill. The built-in catalog also includes six preclinical skills covering study planning, preregistration, statistics, experimental design, FAIR data stewardship and ARRIVE reporting. [Skill Creator guide](docs/SKILL_CREATOR.md)
- **Active-job controls** — Owners can pause and resume discovery jobs, reduce their iteration limit, or finish early with a report. [Job controls](docs/JOB_RUN_CONTROLS.md)
- **Artifact inventory** — Download a job’s artifacts to get a ZIP with an RO-Crate inventory of the files you received and their sizes.
- **Recorded executor calls** — The job-detail API reports successful and failed code executions recorded in the analysis log. Jobs without matching entries show zero for both counts.
- **Skill provenance** — New discovery jobs record which skill files the agent received. Owners and direct collaborators can download the verified files and manifest with the job artifacts. A missing or mismatched snapshot is flagged when verified files cannot be supplied.

## Quick start

Requires Docker, [uv](https://docs.astral.sh/uv/) and credentials for a [model provider](https://docs.openscientist.io/getting-started/#model-providers).

```bash
git clone https://github.com/dhuzard/openscientist.git
cd openscientist
uv run openscientist
```

To test the candidate before it reaches `main`, add `--branch integration/full-instance` to the clone command.

The first run starts a setup wizard, then builds and starts the stack at `http://localhost:8080`. See [Getting started](https://docs.openscientist.io/getting-started/) for details.

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md) and [AGENTS.md](AGENTS.md).

## License

See [LICENSE](LICENSE).
