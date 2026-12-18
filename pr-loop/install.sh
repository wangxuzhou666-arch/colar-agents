#!/usr/bin/env bash
# 把 PR loop 起步包装进一个目标仓。纯 bash + python3（标准库），可以重复运行。
#
# 用途：新仓第一天接入 PR loop：脚本、配置模板、AGENTS.md 里的流程段一次装好。
# 输入：install.sh <目标仓路径>（仓里的任意路径都行，按 git 仓根算）。
# 输出（都在目标仓的工作区里，不碰 git 历史、不暂存、不提交、不推送）：
#   scripts/pr-loop/  pr_loop_config.py pr_lane.py known_red.py gate_status.py batch.py pr-loop.schema.json
#                     REVIEW-BRIEF.md —— 每次都覆盖成起步包当前版本（升级就是重跑一次）。
#   pr-loop.json      仓根的配置；已存在就原样保留，只在没有时从模板生成。
#   AGENTS.md         追加 / 刷新 `<!-- pr-loop:begin -->` 与 `<!-- pr-loop:end -->` 之间的一段；标记已在就原地替换，
#                     不重复追加，标记以外的内容一字不动；文件不存在就新建。
# 退出码：0 装好 · 2 用法错、目标不是 git 仓库、AGENTS.md 里的标记不成对（不动它，人来修）。
set -euo pipefail

KIT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SCRIPTS=(pr_loop_config.py pr_lane.py known_red.py gate_status.py batch.py pr-loop.schema.json)

if [ "$#" -ne 1 ]; then
  echo "用法：install.sh <目标仓路径>" >&2
  exit 2
fi
if ! target="$(git -C "$1" rev-parse --show-toplevel 2>/dev/null)"; then
  echo "install.sh：$1 不是 git 仓库（或不存在）" >&2
  exit 2
fi

# AGENTS.md 先处理：标记不成对时整个安装不落地，免得装了一半
python3 - "$target/AGENTS.md" "$KIT_DIR/templates/AGENTS-pr-loop.md" <<'PY'
import sys
from pathlib import Path

BEGIN, END = "<!-- pr-loop:begin -->", "<!-- pr-loop:end -->"
agents, template = Path(sys.argv[1]), Path(sys.argv[2])
block = f"{BEGIN}\n{template.read_text(encoding='utf-8').rstrip()}\n{END}\n"
text = agents.read_text(encoding="utf-8") if agents.exists() else ""
counts = (text.count(BEGIN), text.count(END))
if counts == (0, 0):
    updated = text + ("\n" if text and not text.endswith("\n") else "") + ("\n" if text else "") + block
elif counts == (1, 1) and text.index(BEGIN) < text.index(END):
    head, rest = text.split(BEGIN, 1)
    tail = rest.split(END, 1)[1].removeprefix("\n")
    updated = head + block + tail
else:
    print(f"install.sh：{agents} 里的 pr-loop 标记不成对（begin {counts[0]} 个、end {counts[1]} 个），没有改它；修好再重跑",
          file=sys.stderr)
    sys.exit(2)
agents.write_text(updated, encoding="utf-8")
PY

dest="$target/scripts/pr-loop"
mkdir -p "$dest"
for name in "${SCRIPTS[@]}"; do
  cp "$KIT_DIR/$name" "$dest/$name"
done
cp "$KIT_DIR/templates/REVIEW-BRIEF.md" "$dest/REVIEW-BRIEF.md"

if [ -e "$target/pr-loop.json" ]; then
  config_note="pr-loop.json 已存在，原样保留"
else
  cp "$KIT_DIR/pr-loop.example.json" "$target/pr-loop.json"
  config_note="pr-loop.json 已从模板生成：先填 test_roots、docs_dirs、full_gate、required_gates"
fi

echo "install.sh：已装进 $target"
echo "  scripts/pr-loop/  ${SCRIPTS[*]} REVIEW-BRIEF.md"
echo "  $config_note"
echo "  AGENTS.md 的 pr-loop 段已刷新"
echo "没有暂存、没有提交；看过 git status 再自己提交。"
