# Bundled pattern prompts

Default system prompts for yanger's `fabric_analyze` and `fabric_analyze_batch` MCP tools when
they run on the MCP **sampling** backend (the connected MCP client's own model runs the prompt),
and for the MCP prompts list (`prompts/list`, `prompts/get`).

| Pattern          | What it asks the model for                                            |
|------------------|-----------------------------------------------------------------------|
| `summarize`      | a one-sentence gist, the main points in order, and things to act on   |
| `extract_wisdom` | key ideas, exact quotes, claims with their support, advice, mentions  |

## How they are used

They follow the on-disk layout of [Fabric](https://github.com/danielmiessler/fabric)
(`<name>/system.md`), so a pattern of the same name in the user's own Fabric folder
(`~/.config/fabric/patterns/<name>/system.md`) always overrides the copy here. yanger falls back
to these files only when that user file does not exist. A user file that exists but is blank or
unreadable is reported as `pattern_not_found`, not replaced. Results say which copy ran
(`pattern_source: "user"` or `"bundled"`).

Local Fabric (`backend='fabric'`) is unaffected: the `fabric` binary resolves its own patterns.

## Provenance

These prompts were written for yanger. No text from Fabric's pattern files was copied or
paraphrased; only the folder layout and the two pattern names are shared, so that a user's Fabric
files can replace them. They are covered by yanger's MIT licence, as declared by
`license = {text = "MIT"}` in yanger's `pyproject.toml` (the repository has no separate LICENSE
file). Fabric's own patterns, under Fabric's MIT licence, are at
https://github.com/danielmiessler/fabric.

Provenance lives here rather than in `system.md`, because the whole of `system.md` is sent to the
model as its system prompt.
