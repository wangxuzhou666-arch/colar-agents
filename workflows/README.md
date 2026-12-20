# Workflows — 真身目录（repo + symlink deploy）

Workflow 脚本的单一真相源。部署是**目录级**软链：`~/.claude/workflows` 整个目录指回本目录
（`~/.claude/workflows -> ~/Desktop/colar-agents/workflows`），本目录里的文件就是生效的那份。
这和 commands/ 与 agent 的逐文件软链不同（那两处见 e4303ec）。

新增 workflow：文件写进本目录即可，不用再建链接。核对部署：`readlink ~/.claude/workflows` 应输出本目录的绝对路径。

⚠️ 不要对单个文件跑 `ln -sf <本目录>/<name>.js ~/.claude/workflows/<name>.js`：目标路径会穿过目录软链落回本目录，
`ln -sf` 先删掉 master，再在原位建一个指向自己的链接 —— exit 0、不报错，文件从此读不出来。
`scripts/install.sh` 的 `install_claude_code` 里 workflows 那段就是这样逐文件 `ln -sf`，在目录软链拓扑下别跑它。

- `expert-panel.js` — 多专家并发 fan-out + 证据门控 + 对抗验证 + 保留异见合成。
  args 契约见脚本头注释 + memory `feedback_expert_panel_args_contract.md`。
