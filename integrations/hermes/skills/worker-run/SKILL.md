---
name: worker-run
description: "把吃内存、吃 CPU、要显卡的任务从 Mac 派到工作机（另一台带 N 卡的笔记本，跑 Linux）上跑，日志、退出码、结果文件自动回来；任何 git 仓都能用，不用为项目配置。平时照旧走 `heavy_slot.py run`，它自己会两边排、先轮到谁就在谁那里跑；要显卡、要取回产物、要指定在那边跑时才直接用 `worker_run.py run`。治六类坑：Linux 上的假红当成真红去改代码 · 在工作机上因为缺数据被跳过的用例当成验过了 · 把部署、密钥、登录过的浏览器派过去 · 被 git 忽略的数据没送过去，还以为跑的是同一套 · 退出码 75 和 125 混着处理，重跑或漏跑 · 断线当成任务没了，又派一遍。Use when: a test suite, build, model inference or script is too heavy for the Mac; a job needs the NVIDIA GPU; heavy_slot says a job is queued on or running on the worker; or a worker run came back red, unreachable, or with exit code 75 / 125 / 137 and you must decide what to do next."
version: 1.0.0
source: session-derived (2026-12-23)
---

# 工作机：把重活派出去

Mac 内存小，几个 session 同时跑测试、构建就会卡住。工作机是另一台笔记本：16 线程、给任务用的内存一共 16G、一块 6G 显存的 N 卡。
Mac 经 SSH 把代码送过去，在那边跑，日志实时回来。连接只由 Mac 发起，代码只落在工作机的加密盘上，钥匙在 Mac。

脚本都在 `~/Desktop/colar-agents/scripts/`，细节看各自的文件头：

- `heavy_slot.py`：排队。认得出的测试和检查自动两边排。
- `worker_run.py`：直接派到工作机。
- 塔台 <http://127.0.0.1:4317>：两台各自多忙、在跑什么。

## When to Use

- 全量测试、构建、模型推理这类重任务，Mac 上要排队、内存吃紧或 CPU 满了
- 要 N 卡（CUDA）
- heavy_slot 的输出提到工作机，要弄清它怎么判的
- 派出去的任务红了、断了，要决定下一步

**不派，只在 Mac 跑：**

- 部署、发布，和任何要生产密钥、云凭证的
- 要登录过的浏览器、钥匙串、本机账号的
- 要读客户资料、数据库、`.env` 的。这些不会自动送；非送不可就先逐项问 Colar
- macOS 专有的：打包、签名、`osascript`、LaunchAgent、MPS
- dev server 这类常驻服务：Mac 连不到工作机上的端口

## Procedure

### 1. 平时：照旧走 heavy_slot

```bash
python3 ~/Desktop/colar-agents/scripts/heavy_slot.py run --label <名字> -- <原来的命令>
```

- 不想占重任务槽就把 `run` 换成 `admit`。它按这个顺序定在哪跑：
  - 整套 pytest（没点名文件、没用 `-k` 挑）：总是先问工作机，最多等 5 分钟，没接下再两边一起等。环境里装了 pytest-xdist 就在那边开 8 路跑。
  - 其他 pytest、而 Mac 上还有别的在跑，或者 Mac 的 CPU 满了（≥ 85%）：先问工作机，约 30 秒没接下再两边一起等。
  - 其余的 Mac 能起就直接在 Mac 起，要排队就两边一起排。
- Mac 上同时跑的到了 3 个，新的就一个一个放；大任务到了 5 个就等跑完一个。最多等约 10 分钟，等不到照常放行。等的时候别再起一份。
- 整套 pytest 直接敲、或者写在临时脚本里直接跑，会被 hook 拦下来，提示里就是改法：`admit` 写在脚本里 pytest 那一行前面，不要包在脚本外面。
- 公认的测试和检查自动两边排：pytest、unittest、`vitest run`、jest、`node --test`、`tsx --test`、`tsc --noEmit`、eslint、`ruff check`、
  mypy、pyright。写在 `npm test`、`uv run`、`bash -c` 里面的也认得，只有 pytest 例外：直接写，套在 `bash -c` 或脚本里就只在 Mac 排。
- 其他命令默认留在 Mac。确定它只用仓里的代码、在哪跑都一样，就加 `--anywhere`。
- 一定要在 Mac 跑（读本机的私有文件、对照环境差异）就写 `--here --why <原因>`。只写 `--here` 不算数。
- 命令里写着密钥的留在 Mac，加了 `--anywhere` 也不送。环境变量只带认得的：测试工具自己的开关、数字、真假、本机真有的路径。
- pytest 在工作机上没过的和跳过的，会自动在 Mac 上再跑一遍那几条。最后的退出码已经算上这一步，直接用。
- 退出码 75：没排到；或者大部分跑完了，但 Mac 内存一直太紧，剩那几条没能再跑。都不算数，过会儿重跑。

### 2. 要显卡、要取回产物、要指定在那边跑

在仓里，原来的命令一个字不改，前面加一段：

```bash
W=~/Desktop/colar-agents/scripts/worker_run.py
python3 $W run --label <名字> --mem 8G -- <命令>
python3 $W run --gpu --pull out -- .venv/bin/python infer.py
```

- 代码（含没提交的改动）自动送，依赖按 Mac 上装的版本自动装。一个仓第一次跑要下载依赖，比较慢，之后走缓存。
- 被 git 忽略的数据文件不送。命令要读就 `--send 路径`，合计 50M 以内。
- 命令里写明的输出位置（`> x.log`、`-o x`）自动放回原处；别的用 `--pull 路径`。新写出来又没取回的文件，跑完会列给你看。
- `--mem` 是上限，默认 8G，超过就被杀掉。所有任务的 `--mem` 加起来不超过 16G，按实际要用的给，给大了别人就要排队。
- 命令不经过 shell，要管道就写 `-- bash -c '…'`；标准输入不送，heredoc 先写成脚本文件。

在 Claude Code 里用 `run_in_background` 跟着跑，跑完有通知。任务和连接无关：断网、合盖、停掉跟随的进程，它都照跑。

```bash
python3 $W attach <任务号>      # 重新跟上：日志、结果、退出码都有，跑完了也能取
python3 $W list                 # 工作机上还留着的任务
python3 $W cancel <任务号>
python3 $W status               # 那台现在多忙
```

### 3. 看退出码

| 退出码 | 意思 | 怎么办 |
|---|---|---|
| 75 | 命令确定没有开始：连不上、没排到、依赖没装上 | 放心在 Mac 上跑 |
| 125 | 工具自己出错，或者开始之后断了 | 看 `worker-run:` 开头的那几行。给了任务号就先 `attach`，别直接重跑 |
| 137 | 超过 `--mem`（那几行里会写明） | 加大再派 |
| 130 / 143 | 跟随被打断，或者任务被取消 | `list` 看它还在不在跑 |
| 其他 | 任务自己的退出码 | 红了先看下一节 |

### 4. 红了，先排除环境差异

依赖版本和 Mac 对齐，但那边是 Linux，下面这些会红，不是代码的错：

- 用到 macOS 自带的程序或文件：`osascript`、`launchctl`、`plutil`、系统字体、`/usr/bin/time -l`
- 读被 git 忽略的数据、家目录里别的东西

把红的那几条在 Mac 上单独跑一遍，Mac 上也红才算真红。

绿了也看一眼跳过了几条：「缺某样东西就跳过」的用例，在工作机上缺的往往只是没送过去的数据，在 Mac 上是真会跑的。跳过不等于验过。

走 heavy_slot 的 pytest，这两步都已经自动做了。

## Pitfalls

| 坑 | 表现 | 解 |
|---|---|---|
| Mac 上这个仓没装依赖 | 几百上千条一起红，报 `Cannot find package` / `No module named` | 工作机照 Mac 上装的样子装，Mac 没有 `node_modules` / `.venv` 它就不装。加 `--setup 'npm ci'` 这类命令 |
| 工作机没醒 | 「连不上工作机」 | 那台没开、没插电，或者 Windows 重启后没人登录。请 Colar 开机并登录 Windows；这期间 heavy_slot 自动只在 Mac 上排 |
| 环境里有认不出的变量 | 「认不出环境变量 X 是开关还是密钥」，任务只在 Mac 排 | 是开关就写进命令：`-- env X=mock pytest …`；是密钥就让它留在 Mac，别写进命令 |
| 钥匙串在等人 | 「解锁等了 60 秒没有结果」 | Mac 屏幕上有个要点「允许」的弹窗，请 Colar 点一下。别自己去读那把钥匙 |
| 改过 `worker_run_remote.py` | 新旧两半对不上，报错或行为没变 | 跑一次 `worker_run.py bootstrap`，几秒钟，可以重复跑 |
| 两个任务占同一个端口 | 端到端测试连到了别人的服务 | 起服务的任务一次派一个 |
| 仓的历史里有客户资料 | 送代码会带上当前分支的历史 | 剪掉敏感内容、重新开根之前的旧分支会自动拒绝；其他的认不出来，别从那种分支派 |
| 以为 `--detach` 就完事 | 任务红了没人知道 | `--detach` 之后一定要有一次 `attach` 拿退出码 |

## Verification

看 heavy_slot 的标准错误就知道这次在哪跑的：

- 「任务 … 已在工作机上跑」：去了工作机。
- 「轮到本机了，在本机跑」：两边都排了，Mac 先空出来。
- 「没去工作机：…」：只在 Mac 排，冒号后面是原因。

## Why This Skill Exists

多个 session 并行时，任务大部分时间花在等 Mac 的内存上，而另一台带显卡的电脑闲着。脚本把「送代码、装依赖、排队、取结果」做成了一条命令，
剩下要人判断的只有三件事：该不该派、红了是真是假、断了要不要重跑。本文件只写这三件。

## Related

- `scripts/hooks/bash_pitfall_guard.sh` 规则 10、11：手跑的重任务会被拦到 heavy_slot
- [wt-discipline](../wt-discipline/SKILL.md)：在哪棵工作树里起任务
