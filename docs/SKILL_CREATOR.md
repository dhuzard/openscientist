# Skill Creator

Open **Skills → Create skill**. Enter the purpose of the skill and the conditions for using it. You can write the Markdown yourself, run checks, preview it, accept the current text and download **SKILL.md**. Editing the brief or the draft clears acceptance. Exporting a file leaves the instance’s enabled skills unchanged.

**Generate with AI** submits a one-iteration draft job to the usual job queue. Starting it requires an approved account, and the same job budget and model gateway apply as for other jobs. The model receives the brief, draft and revision feedback with no tools. The page shows the proposed text when the run finishes. If you close the editor, open the completed job from **Jobs** and choose **Review in Skill Creator**. The job owner can reopen the generated revision. Later manual edits exist only in the open page until downloaded.

Fenced Python in a skill is an example the research agent can adapt and explicitly run through `execute_code`. Saving or previewing a skill does not execute code or register an MCP server. To enable the reviewed file, publish it through your normal skill-source workflow.

For Responses-based providers, select a model in the instance configuration before requesting a draft. The tool-free Responses call uses that model explicitly.
