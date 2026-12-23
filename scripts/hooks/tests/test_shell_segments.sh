#!/usr/bin/env bash
# shell_segments.py 的切词自证：每条用例逐段、逐词精确比较，重点是 here-string（<<<）与 heredoc（<< / <<-）的边界。
#
# 跑法：bash scripts/hooks/tests/test_shell_segments.sh
# 变异验证：HOOKS_DIR=<放了改坏的 shell_segments.py 的目录> bash 本脚本。用例标签分两组：
#   D* 判别组：依赖 <<< 的处理；C* 对照组：<<< 之外的既有切词口径，下面任何一个变异体都不许让它转红。
# 变异清单：
#   删掉 <<< 分支、<< 分支的条件写回「是 << 且不是 <<<」 → D 组全部转红
#   end_segment 不清 drop_next_word                     → D30 D31 D32 转红（括号里的命令词 / 下一行的命令词被吞）
#   end_word 不丢那个词（当普通参数留下）               → 凡是 <<< 后面有词的 D 例转红
#   <<< 只吃运算符、词照样排队成 heredoc 定界符         → 词后面还有别的行的 D 例转红
#
# 期望值的写法：每个简单命令一对方括号，里面是「命令词 basename + 其后的词」，按 shell 规则加引号
# （带空格 / $ / < 的词会显示成 'a b'），所以「一个词 a b」和「两个词 a、b」不会混成一样。
set -u

HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
HOOKS_DIR=${HOOKS_DIR:-$HERE/..}
pass=0
fail=0

check() {  # $1 标签 · $2 命令串 · $3 期望 · $4 实得
  if [ "$4" = "$3" ]; then
    pass=$((pass + 1))
  else
    fail=$((fail + 1))
    echo "FAIL $1"
    echo "   cmd:  $2"
    echo "   want: $3"
    echo "   got:  $4"
  fi
}

expect_commands() {  # $1 标签 · $2 命令串 · $3 期望的各段（引号不平衡、整条不切时是 None）
  local got
  got=$(printf '%s' "$2" | python3 -B -c 'import shlex, sys
sys.path.insert(0, sys.argv[1])
from shell_segments import first_hit, split_segments
cmd = sys.stdin.read()
seen = []
first_hit(cmd, lambda base, rest, assigns: seen.append([base, *rest]))
print("None" if split_segments(cmd) is None else " ".join("[" + shlex.join(words) + "]" for words in seen))' "$HOOKS_DIR" 2>&1)
  check "$1" "$2" "$3" "$got"
}

expect_detail() {  # $1 标签 · $2 命令串 · $3 期望的 Segment 列表，每行一段：words quoted live sep_before 的 JSON
  local got
  got=$(printf '%s' "$2" | python3 -B -c 'import json, sys
sys.path.insert(0, sys.argv[1])
from shell_segments import split_segments_detail
for segment in split_segments_detail(sys.stdin.read()):
    assert len(segment.words) == len(segment.quoted) == len(segment.live), segment
    print(json.dumps(segment))' "$HOOKS_DIR" 2>&1)
  check "$1" "$2" "$3" "$got"
}

# ---- here-string 不开启 heredoc 正文 ----
expect_commands "C01 没有 <<<：换行后的命令照常切出"   $'cat a.txt\ngit push --force origin main'  "[cat a.txt] [git push --force origin main]"
expect_commands "D01 <<< 之后换行的命令不被吞"         $'cat <<< x\ngit push --force origin main'  "[cat] [git push --force origin main]"
expect_commands "D02 <<< 之后同一行的命令"             "cat <<< x; git push --force origin main"   "[cat] [git push --force origin main]"
expect_commands "D03 <<< 之后隔几行的命令都在"         $'cat <<< x\nls -la\n\ngit status && pwd'   "[cat] [ls -la] [git status] [pwd]"
expect_commands "D04 循环收尾处的 <<<"                 $'while read -r f; do wc -l "$f"; done <<< "$files"\ngit status' "[read -r f] [wc -l '\$f'] [done] [git status]"

# ---- here-string 与真 heredoc 混用：正文仍要跳过，定界符之后的命令必须切出 ----
expect_commands "D10 <<< 在前，下一行起真 heredoc"     $'cat <<< x\ncat <<\'EOF\'\ngit push --force origin main\nEOF\ngit push -f origin x' "[cat] [cat] [git push -f origin x]"
expect_commands "D11 同一条命令 <<< x <<EOF"           $'cat <<< x <<EOF\ngit push --force origin main\nEOF\ngit push -f origin x' "[cat] [git push -f origin x]"
expect_commands "D12 同一条命令 <<EOF <<< x"           $'cat <<EOF <<< x\ngit push --force origin main\nEOF\ngit push -f origin x' "[cat] [git push -f origin x]"
expect_commands "D13 紧贴写 <<<x<<EOF"                 $'cat <<<x<<EOF\ngit push --force origin main\nEOF\ngit push -f origin x' "[cat] [git push -f origin x]"
expect_commands "D14 真 heredoc 在前（正文里有 <<<），之后再来 <<<" $'cat <<\'EOF\'\ncat <<< y\ngit push --force origin main\nEOF\ncat <<< x\ngit push -f origin x' "[cat] [cat] [git push -f origin x]"
expect_commands "D15 <<< 在前，下一行起 <<- heredoc"   $'cat <<< x\ncat <<-EOF\n\tgit push --force origin main\n\tEOF\ngit push -f origin x' "[cat] [cat] [git push -f origin x]"
expect_commands "D16 正文里恰好有一行等于 <<< 的词"    $'cat <<< EOF\ngit status\nEOF\nls'         "[cat] [git status] [EOF] [ls]"

# ---- heredoc 的既有口径不变 ----
expect_commands "C10 << 正文跳过"                      $'cat <<EOF\ngit push --force origin main\nEOF\ngit status' "[cat] [git status]"
expect_commands "C11 << 正文里的 <<< 不是运算符"       $'cat <<EOF\ncat <<< x\nEOF\ngit status'    "[cat] [git status]"
expect_commands "C12 <<- 定界符前可以有 tab"           $'cat <<-EOF\n\tgit push --force origin main\n\tEOF\ngit status' "[cat] [git status]"
expect_commands "C13 << 不认带 tab 的定界符"           $'cat <<EOF\n\tEOF\ngit push --force origin main\nEOF\ngit status' "[cat] [git status]"
expect_commands "C14 << 之后的参数保留、同一行两个 heredoc" $'cat <<A - <<\'B C\'\nx\nA\ny\nB C\ngit status' "[cat -] [git status]"
expect_commands "C15 单个 < 仍是普通词"                $'cat < x.txt\ngit status'                  "[cat '<' x.txt] [git status]"
expect_commands "C16 引号里的 <<< 是字面量"            $'echo "cat <<< x"\ngit status'             "[echo 'cat <<< x'] [git status]"
expect_commands "C17 注释里的 <<< 不算"                $'ls # cat <<< x\ngit status'               "[ls] [git status]"

# ---- <<< 只吃一个词，且那个词走正常切词 ----
expect_commands "D20 单引号词含空格"                   $'cat <<< \'a b\'\ngit status'              "[cat] [git status]"
expect_commands "D21 双引号词含分号、紧贴写"           $'cat <<<"a; b"\ngit status'                "[cat] [git status]"
expect_commands "D22 无空格 <<<x"                      $'cat <<<x\ngit status'                     "[cat] [git status]"
expect_commands "D23 变量词"                           $'cat <<< $VAR\ngit status'                 "[cat] [git status]"
expect_commands "D24 反斜杠转义的空格"                 $'cat <<< a\\ b\ngit status'                "[cat] [git status]"
expect_commands "D25 空串也是一个词"                   $'cat <<< "" -n\ngit status'                "[cat -n] [git status]"
expect_commands "D26 续行之后的词"                     $'cat <<< \\\n  x -n\ngit status'           "[cat -n] [git status]"
expect_commands "D27 多行引号词"                       $'cat <<< "a\nb"\ngit status'               "[cat] [git status]"
expect_commands "D28 后面的普通参数保留"               'grep -c foo <<< "$text" -i'                "[grep -c foo -i]"
expect_commands "D29 词长得像旗标也不是参数"           "git commit <<< --no-verify -m x"           "[git commit -m x]"
expect_commands "C20 <<< 的词引号不平衡 → 不切"        $'cat <<< \'x\ngit status'                  "None"
expect_commands "C21 <<< 之后的引号不平衡 → 不切"      $'cat <<< x "y\ngit status'                 "None"

# ---- 「吃一个词」的状态不漏到别处 ----
expect_commands "D30 未加引号的 \$(…) 里的命令完整成段" 'cat <<< $(git push --force origin main)'  "[cat] [git push --force origin main]"
expect_commands "D31 未加引号的反引号里的命令完整成段" 'cat <<< `git push --force origin main`'    "[cat] [git push --force origin main]"
expect_commands "D32 <<< 后面直接换行 / 分号"          $'cat <<<\ngit status; cat <<<; ls -la'     "[cat] [git status] [cat] [ls -la]"
expect_commands "D33 管道接在词后面"                   "cat <<< x | tee -a log"                    "[cat] [tee -a log]"
expect_commands "D34 一条命令两个 <<<"                 "cat <<< a <<< b -n"                        "[cat -n]"

# ---- words / quoted / live 三个列表等长对齐：被丢的词三个列表都不留，它的「含引号」标记也不粘到下一个词 ----
expect_detail "D40 丢词后三个列表仍对齐" "grep -c \"foo\" <<< 'a b' -i | tail -3; echo '\$?' \$?" \
'[["grep", "-c", "foo", "-i"], [false, false, true, false], ["grep", "-c", "foo", "-i"], ""]
[["tail", "-3"], [false, false], ["tail", "-3"], "|"]
[["echo", "$?", "$?"], [false, true, false], ["echo", "\u0000\u0000", "$?"], ";"]'

echo "PASS $pass / FAIL $fail"
[ "$fail" -eq 0 ]
