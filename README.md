# bron · Cross-model debate & delivery

Put **OpenAI Codex, DeepSeek, Kimi, Claude or Gemini** on opposite sides
of the same question. Models from different vendors form independent views
before seeing each other's answers. They challenge assumptions with evidence,
then a worker implements the agreed plan in an isolated Git worktree.

[![CI](https://github.com/dzqqqq33/agentrelay-BRON/actions/workflows/ci.yml/badge.svg)](https://github.com/dzqqqq33/agentrelay-BRON/actions/workflows/ci.yml)
[![Python 3.10+](https://img.shields.io/badge/Python-3.10%2B-3776AB)](https://www.python.org/downloads/)
[![MIT](https://img.shields.io/badge/license-MIT-green)](LICENSE)
![Zero runtime dependencies](https://img.shields.io/badge/runtime_deps-0-00897B)

```text
              +--> Codex    --+
Same brief ---|               +--> Compare evidence --> Resolve disputes
              +--> DeepSeek --+                               |
                                                              v
   Land <--- Verify & review <--- Checkpoint SHA <--- Worktree + locked spec
```

**bron** is the conversational Skill. **relay** is the local command it runs.
Try the [offline demo](#documentation--zero-key-demo) before connecting a model.

## Pick a starting point

| Goal | Who does what | Start here |
| --- | --- | --- |
| Debate only | Two models assess a proposal independently. You decide disputed points. | [Cross-model debate](skills/cross-model-debate/SKILL.md) |
| Analyze and deliver | Codex App or Claude Code hosts the discussion with DeepSeek. Codex CLI implements and reviews. | [bron](skills/bron/SKILL.md) · [DeepSeek profile](configs/codex-deepseek.example.toml) |
| Work in Antigravity (AGY IDE) | Gemini leads, Codex challenges and implements. Watch the native side pane at zero model-token cost. | [Gemini + Codex profile](configs/antigravity-codex.example.toml) · [Side pane setup](integrations/antigravity/README.md) |

## Install as a Skill (30s)

Start with Git, Python 3.10+ and Bash on Linux or macOS.
This links the CLI and both Skills to one checkout for Codex App and Claude Code.

```bash
git clone https://github.com/dzqqqq33/agentrelay-BRON.git && (
  cd agentrelay-BRON || exit 1
  mkdir -p "$HOME/.local/bin" "$HOME/.codex/skills" "$HOME/.claude/skills"
  ln -s "$PWD/bin/relay" "$HOME/.local/bin/relay"
  for dir in "$HOME/.codex/skills" "$HOME/.claude/skills"; do
    for skill in bron cross-model-debate; do
      if [ ! -e "$dir/$skill" ]; then
        ln -s "$PWD/skills/$skill" "$dir/$skill"
      fi
    done
  done
)
export PATH="$HOME/.local/bin:$PATH"
relay roles show
```

If your Codex client discovers Skills under `~/.agents/skills`, substitute
that directory for `~/.codex/skills`. Start a new session with the same
`PATH` and provider credentials. Desktop apps may need these set separately.

## Use in Conversation

**Debate only** · Ask for the strongest evidence on each side.

> 用 cross-model-debate 让 Claude 和 Codex 独立判断xxxxx。列出分歧和验证方法，先不改代码。

For a DeepSeek peer, set `DEEPSEEK_API_KEY` in the host environment.
Keep the key out of chat, profiles and Git.

**First session** · Choose a peer and save your preferences.

> 用 bron 和 ds 一起分析xxxxx，用 medium 落实并存为默认，以后不询问权重。

**Next session** · Describe the next task and reuse the saved roles.

> 使用 bron 分析和落实，为离线重试补充回归测试。

The current session writes its own analysis before reading the peer's.
The saved profile sets analyst weights and lead authority.
Inspect the template anytime with `relay roles show`.

[Conversation recipes and profile settings →](docs/reference.md#conversation-and-saved-profiles)

## Why bron (agent-relay)?

- **Independent opinions.** Analysts submit blind first rounds before weighted arbitration exposes disagreements.
- **Review the exact change.** A Git worktree isolates edits and a commit SHA ties approval to the reviewed patch.
- **Keep a partner.** Bind one peer session to each owner and bring conclusions back after a fork.
- **Mix providers.** Combine a local coding CLI with a read-only HTTP analyst using only the Python standard library.
- **See what needs you.** The local web inbox groups decisions, reviews and pending panels without spending model tokens.

## Supported Models & Providers

| Agent or model | Tool-capable CLI | Read-only HTTP key |
| --- | --- | --- |
| Codex | `codex` | — |
| Claude Code | `claude` | — |
| DeepSeek | `claude` | `DEEPSEEK_API_KEY` |
| Kimi | `claude` | `MOONSHOT_API_KEY` or `KIMI_API_KEY` |
| GLM | `claude` | `ZHIPU_API_KEY` |
| Gemini | `gemini` | — |

For analysis and review, DeepSeek, Kimi and GLM automatically use built-in
HTTP when Claude Code is absent and the matching key is set.
Execution needs a tool-capable CLI. HTTP sends the prompt and may include
review diffs and workspace names. Check [what leaves your machine](docs/reference.md#provider--chinese-model-support-matrix).

Check local availability from the checkout without calling a model.

```bash
relay providers check --profile configs/codex-deepseek.example.toml
```

## Documentation & Zero-Key Demo

From the checkout root, run the offline demo with no accounts or API keys.

```bash
./bin/relay demo
```

For live runs, open the **Action Required** inbox with `relay serve --open`.

### How Relay stores and displays work

Relay keeps the run board, panel decisions and partner sessions in separate local files. The CLI, browser dashboard and Antigravity side pane share the same run status and verification records. Use `relay status "$RUN" --detail --tail 40` to inspect the current checkpoint, review patch, verification logs and recent activity. See [state and locking](docs/PROTOCOL.md#state-and-locking) for how writes and recovery work.

### Where to go next

| I want to… | Start here |
| --- | --- |
| See how the host coordinates a peer | [bron Skill](skills/bron/SKILL.md) |
| Walk through a task from brief to merge | [Workflows](docs/workflows.md) |
| Look up commands | [CLI reference](docs/reference.md) |
| Understand review gates, retries and recovery | [Protocol](docs/PROTOCOL.md) |
| Choose models, roles and weights | [Example profiles](configs/) |
| Diagnose setup or landing issues | [Troubleshooting](docs/reference.md#troubleshooting) |

## Contributors

Built by [@dzqqqq33](https://github.com/dzqqqq33) in collaboration with **OpenAI Codex** and **Google Gemini**.
