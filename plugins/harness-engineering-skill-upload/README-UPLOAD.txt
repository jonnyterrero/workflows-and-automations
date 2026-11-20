Harness Engineering skill — install guide
==========================================

Source of truth:  .claude/skills/harness-engineering/
Upstream:         https://github.com/walkinglabs/learn-harness-engineering (MIT)
Pinned commit:    see .claude/skills/harness-engineering/upstream.json
Refresh/rebuild:  scripts/sync-harness-engineering-skill.sh

Invoke it the same way everywhere: describe the problem ("my agent forgets
context between sessions", "audit this AGENTS.md", "design a maker/checker
loop", "explain lecture 9"), or name it explicitly ("use harness-engineering").


1. Claude Code (CLI / desktop / web) — automatic in this repo
-------------------------------------------------------------
Already active: .claude/skills/harness-engineering is loaded in any session
opened on this repo. Call it with /harness-engineering or just describe the task.

To use it in EVERY project on a machine:
    scripts/sync-harness-engineering-skill.sh --install-user
(copies the skill to ~/.claude/skills/harness-engineering)


2. Claude.ai (web, desktop app, mobile) — upload once, works everywhere
-----------------------------------------------------------------------
a) Build the zip:
       scripts/sync-harness-engineering-skill.sh --package
   -> plugins/harness-engineering-skill-upload/dist/harness-engineering.zip
   (zips are gitignored; build locally, or download the repo and zip the
    .claude/skills/harness-engineering folder yourself — the folder itself
    must be the top-level entry in the zip)
b) claude.ai -> Settings -> Capabilities -> Skills -> Upload skill -> choose
   the zip. Requires code execution to be enabled. Toggle it on.
c) It now triggers automatically in every chat, including the mobile app.


3. ChatGPT — Project or Custom GPT (works on every plan that has them)
---------------------------------------------------------------------
Files are in plugins/harness-engineering-skill-upload/chatgpt/
  - instructions.md                    -> paste as instructions (< 8,000 chars)
  - harness-engineering-knowledge.md   -> upload as the ONE knowledge file

Option A — Project (simplest):
  chatgpt.com -> Projects -> New project "Harness Engineering"
  -> Instructions: paste instructions.md
  -> Files: upload harness-engineering-knowledge.md

Option B — Custom GPT (shareable, callable with @ in any chat):
  chatgpt.com -> Explore GPTs -> Create -> Configure
  -> Name: Harness Engineering
  -> Instructions: paste instructions.md
  -> Knowledge: upload harness-engineering-knowledge.md
  -> Capabilities: enable Code Interpreter (lets it read the knowledge file
     precisely and emit downloadable files). Web search optional.
  -> Conversation starters:
       Diagnose why my coding agent keeps failing
       Create a minimal harness for my repo
       Audit my AGENTS.md / CLAUDE.md
       Design a maker/checker loop for a recurring task
  Then in any chat type @Harness Engineering to pull it in.

Option C — ChatGPT/Codex native skills (if your workspace shows "Skills"):
  Upload dist/harness-engineering.zip. The SKILL.md format plus
  agents/openai.yaml is the same layout OpenAI's skills use. Codex CLI:
  copy the folder into ~/.codex/skills/harness-engineering.


Keeping everything in sync
--------------------------
    scripts/sync-harness-engineering-skill.sh --package
pulls the latest upstream, refreshes the vendored references/templates/
scripts, regenerates the ChatGPT knowledge file, and rebuilds the zip.
Then re-upload the zip to claude.ai and the knowledge file to ChatGPT.
Pin a version with --ref <tag|sha>. If upstream's own SKILL.md changed, the
script prints a warning — merge useful changes into our SKILL.md by hand.
