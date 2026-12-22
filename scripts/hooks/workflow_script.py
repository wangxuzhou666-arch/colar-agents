#!/usr/bin/env python3
"""Workflow 脚本（纯 JavaScript）的静态分析：哪些 agent() 调用看不出写了 model。

使用方：agent_model_check.py。规则与已知边界见 agent_model_guard.sh 头部注释，这里只记实现取舍。
不是通用 JS 解析器，只认判定用得到的部分，没见过的写法一律落到「看不出」：
  切词    字符串、模板文字、注释、正则各自成词，里面的 agent( / model: 不是代码；${…} 里照常切词
  作用域  const / let / var / function / 形参 / catch / for 头里声明的名字，各归各的范围：
          两处同名的 opts 不会串，被形参遮住的常量也不会冒充
  求值    只追 options 那个表达式可能取到的值：对象字面量、同一份脚本里的常量和它的属性、展开、
          三元与 || ?? &&（每一支都算）、X.model = …、同脚本函数的返回值、Object.assign / Object.freeze
括号、引号不配对抛 ScriptSyntaxError：这种脚本 Claude Code 自己也会拒绝启动。
"""
import re
from typing import NamedTuple

WORD, NUMBER, STRING, REGEX, PUNCT = "word", "number", "string", "regex", "punct"

SKIPPED = re.compile(r"(?:[\s\ufeff]+|//[^\n]*|/\*.*?\*/)+", re.S)
TOKEN = re.compile(
    r"(?P<word>(?:[^\W\d]|[$#\\])[\w$\\\u200c\u200d]*)"
    r"|(?P<number>\.?\d(?:[eE][+-]\d|[\w.])*)"
    r"|(?P<string>\"[^\"\\\n]*(?:\\.[^\"\\\n]*)*\"|'[^'\\\n]*(?:\\.[^'\\\n]*)*')"
    r"|(?P<punct>\.\.\.|=>|\?\.(?!\d)|\+\+|--|(?:&&|\|\||\?\?|\*\*|<<|>>>?|[=!]=|[-+*/%&|^<>=!])=?|.)",
    re.S)
REGEX_LITERAL = re.compile(r"/(?![*/])(?:[^\\/\[\n]|\\.|\[(?:[^\]\\\n]|\\.)*\])+/\w*")
TEMPLATE_TEXT = re.compile(r"[^`\\$]*(?:(?:\\.|\$(?!\{))[^`\\$]*)*", re.S)

TEMPLATE_OPEN, TEMPLATE_CLOSE = "`", "`/"  # 模板的两个反引号当一对括号，收尾那个换个写法好区分
BRACKETS = {"(": ")", "[": "]", "{": "}", "${": "}", TEMPLATE_OPEN: TEMPLATE_CLOSE}
CLOSERS = frozenset(BRACKETS.values())

# 后面必然还跟着东西的关键字：它们不会是一个值的结尾，所以其后的 / 是正则，其后的换行也不断句
PREFIX_KEYWORDS = frozenset(
    "return typeof case in of do else delete void throw new instanceof yield await const let var function class "
    "extends default if for while with switch try finally export import".split())
# 其后的 { 是对象字面量或解构；其余词后面的 { 是语句块 / 类体
OBJECT_KEYWORDS = frozenset(
    "return typeof case in of delete void throw new instanceof yield await const let var extends default export "
    "import".split())
CONTROL_KEYWORDS = frozenset(("if", "while", "for", "with", "switch"))
ASSIGNMENTS = frozenset(("=", "||=", "&&=", "??="))
SPREAD = "..."


class ScriptSyntaxError(ValueError):
    """括号或引号不配对。"""


class Definition(NamedTuple):
    """给一个名字赋值的一处。start == end 表示追不到的来源：形参、解构、循环变量、没给初值、async 函数。"""
    at: int          # 被赋值的名字
    start: int       # 右边的表达式
    end: int
    key: str         # X.key = … 的 key；给 X 整个赋值时是 None
    settled: bool    # 自成一条语句、且和声明在同一层：执行到后面时一定已经生效


class Scope(NamedTuple):
    start: int
    end: int
    names: dict      # 名字 → [Definition]，按出现顺序


class Value(NamedTuple):
    """表达式可能取到的一个值：一段对象字面量 / 函数 / 字符串 / Object.assign(…)。"""
    start: int
    end: int
    resolving: frozenset = frozenset()  # 追到这里经过的 Definition.at，防自引用死循环
    patches: tuple = ()                 # 之后对它做的 X.key = …


UNKNOWN = Value(-1, -1)  # 落在词表末尾的哨兵上：不是对象、不是函数、不是字符串


class Script:
    """一份切好词、配好括号、登记好变量的脚本。下标都是词的下标，区间都是半开的 [start, end)。"""

    def __init__(self, source):
        self.source = source
        self.kinds, self.texts, self.offsets = [], [], []
        self.parents = []          # 每个词所在的最内层开括号，-1 是最外层
        self.match = {}            # 开括号 ↔ 闭括号，三元的 ? ↔ :
        self.blocks = set()        # 是语句块 / 函数体 / 类体的 {
        self._tokenize()
        self.lines = self._line_numbers()
        self.function_bodies = set()
        self.scopes = self._find_scopes()
        self._find_declarations()
        self._find_assignments()

    # ---- 对外 ----

    def unnamed_agents(self, exempt_types):
        """看不出写了 model、也不是免检 agentType 的 agent() 所在行。"""
        return [self.lines[k] for k in self._global_uses("agent")
                if self.texts[k - 1] != "typeof" and not self._picks_model(self._arguments(k), exempt_types)]

    def child_workflows(self):
        """workflow('名字') / workflow({ scriptPath: '路径' }) 里写死的子 workflow，写成 tool_input 的形状。"""
        refs = []
        for k in self._global_uses("workflow"):
            for start, end in self._arguments(k)[:1]:
                targets = self._values(start, end)
                refs += [{"name": self._text(target)} for target in targets]
                refs += [{"scriptPath": self._text(path)} for path in self._lookup_all(targets, "scriptPath")[0]]
        return refs

    def meta_name(self):
        """export const meta 里的 name；没有就是 None。"""
        for definition in self.scopes[0].names.get("meta", ()):
            names, _ = self._lookup_all(self._values(definition.start, definition.end), "name")
            return self._text(names[0]) if names else None
        return None

    # ---- 切词 ----

    def _tokenize(self):
        self._opens = []           # 还没闭合的开括号
        self._questions = [[]]     # 每层括号里还没等到冒号的 ?
        source, pos = self.source, 0
        while True:
            skipped = SKIPPED.match(source, pos)
            pos = skipped.end() if skipped else pos
            if pos == len(source):
                break
            char = source[pos]
            if char == TEMPLATE_OPEN or (char == "}" and self._opens and self.texts[self._opens[-1]] == "${"):
                pos = self._template_piece(char, pos)
                continue
            literal = REGEX_LITERAL.match(source, pos) if char == "/" and self._regex_allowed() else None
            token = literal or TOKEN.match(source, pos)
            self._add(REGEX if literal else token.lastgroup, token.group(), pos)
            pos = token.end()
        if self._opens:
            raise ScriptSyntaxError("括号没有闭合")
        self._add(PUNCT, "", len(source))  # 哨兵：往后看一个词不用判越界，texts[-1] 也不会撞上真词

    def _template_piece(self, char, pos):
        """pos 处是模板开头的反引号，或 ${…} 的收尾 }。连同后面的模板文字一起吃掉，返回下一段代码的位置。"""
        self._add(PUNCT, char, pos)
        end = TEMPLATE_TEXT.match(self.source, pos + 1).end()
        if self.source.startswith("${", end):
            self._add(PUNCT, "${", end)
            return end + 2
        if not self.source.startswith(TEMPLATE_OPEN, end):
            raise ScriptSyntaxError("模板字符串没有收尾")
        self._add(PUNCT, TEMPLATE_CLOSE, end)
        return end + 1

    def _add(self, kind, text, offset):
        index = len(self.texts)
        if kind == PUNCT:
            self._pair(index, text)
        self.parents.append(self._opens[-1] if self._opens else -1)
        self.kinds.append(kind)
        self.texts.append(text)
        self.offsets.append(offset)
        if kind == PUNCT and text in BRACKETS:
            self._opens.append(index)
            self._questions.append([])

    def _pair(self, index, text):
        """给即将加入的标点配对：闭括号配开括号，冒号配三元的 ?；顺带给 { 分类。"""
        if text in CLOSERS:
            if not self._opens or BRACKETS[self.texts[self._opens[-1]]] != text:
                raise ScriptSyntaxError("括号不配对")
            self._questions.pop()
            opener = self._opens.pop()
            self.match[opener], self.match[index] = index, opener
        elif text == "{" and self._block_expected():
            self.blocks.add(index)
        elif text == "?":
            self._questions[-1].append(index)
        elif text == ":" and self._questions[-1]:
            question = self._questions[-1].pop()
            self.match[question], self.match[index] = index, question
        elif text in ("'", '"'):
            raise ScriptSyntaxError("字符串没有收尾")

    def _regex_allowed(self):
        """下一个 / 是正则的开头（True）还是除号。"""
        prev = len(self.texts) - 1
        return prev < 0 or not self._ends_value(prev) or (self.texts[prev] == "}" and self.match[prev] in self.blocks)

    def _block_expected(self):
        """下一个 { 是语句块 / 函数体 / 类体（True），还是对象字面量或解构。"""
        prev = len(self.texts) - 1
        if prev < 0 or self._ends_value(prev) or self.texts[prev] in (")", "{", ";", "=>"):
            return True
        if self.texts[prev] == ":":  # 三元的冒号和对象的键后面是值；标签 / case 后面是语句
            return prev not in self.match and (not self._opens or self._opens[-1] in self.blocks)
        return self.kinds[prev] == WORD and self.texts[prev] not in OBJECT_KEYWORDS

    def _line_numbers(self):
        lines, line, seen = [], 1, 0
        for offset in self.offsets:
            line += self.source.count("\n", seen, offset)
            seen = offset
            lines.append(line)
        return lines

    # ---- 词与表达式的边界 ----

    def _is_property(self, k):
        return k > 0 and self.texts[k - 1] in (".", "?.")

    def _is_control_head(self, opener):
        """这个 ( 是不是 if / while / for … 的条件括号。"""
        return self.texts[opener - 1] in CONTROL_KEYWORDS and not self._is_property(opener - 1)

    def _ends_value(self, k):
        """词 k 能不能是一个值的结尾。"""
        text = self.texts[k]
        if self.kinds[k] == WORD:
            return text not in PREFIX_KEYWORDS or self._is_property(k)
        if self.kinds[k] != PUNCT:
            return True
        if text == ")":
            return not self._is_control_head(self.match[k])
        return text in ("]", "}", TEMPLATE_CLOSE, "++", "--")

    def _breaks_before(self, k):
        """词 k 前面的换行会不会自动补分号：上一行是完整的值，这一行又接不上去。"""
        if self.lines[k] == self.lines[k - 1] or not self._ends_value(k - 1):
            return False
        return self.kinds[k] != PUNCT or self.texts[k] in ("{", "!", "~", "++", "--")

    def _skip(self, k):
        """跳过词 k；是开括号就连同整对括号一起跳过。"""
        return self.match[k] + 1 if self.texts[k] in BRACKETS else k + 1

    def _expression_end(self, start):
        """start 处的表达式到哪里为止：同层的 , ; 、闭括号、不属于它的冒号，或自动补分号的换行。"""
        k = start
        while True:
            text = self.texts[k]
            if text in CLOSERS or text in (",", ";", "") or (text == ":" and self.match.get(k, -1) < start):
                return k
            if k > start and self._breaks_before(k):
                return k
            k = self._skip(k)

    def _split(self, start, end):
        """按同层逗号切开，空段（尾逗号）丢掉。"""
        parts, k = [], start
        while k < end:
            if self.texts[k] == ",":
                parts.append((start, k))
                start = k + 1
            k = self._skip(k)
        parts.append((start, end))
        return [part for part in parts if part[0] < part[1]]

    # ---- 作用域与变量 ----

    def _find_scopes(self):
        """所有作用域，按起点排序；形参在这里顺带登记。"""
        scopes = [Scope(-1, len(self.texts), {})]
        for k, text in enumerate(self.texts):
            if k in self.blocks:
                scopes.append(Scope(k, self.match[k], {}))
                opener = self._parameters_before(k)
                if opener is not None:
                    scopes.append(Scope(opener, self.match[k], self._opaque_names(opener + 1, k - 1)))
            elif text == "=>":
                scopes.append(self._arrow_scope(k))
            elif text == "for" and not self._is_property(k):
                opener = k + 2 if self.texts[k + 1] == "await" else k + 1
                if self.texts[opener] == "(":
                    scopes.append(Scope(opener, self._body_end(self.match[opener] + 1), {}))
        return sorted(scopes, key=lambda scope: (scope.start, -scope.end))

    def _parameters_before(self, body):
        """语句块 body 前面的形参括号：function f(…) {、方法 f(…) {、catch (e) {。不是这几种就是 None。"""
        if self.texts[body - 1] != ")" or self._is_control_head(self.match[body - 1]):
            return None
        opener = self.match[body - 1]
        head = self.texts[max(opener - 3, 0):opener]
        if self.lines[body] != self.lines[body - 1] and "function" not in head and head[-1:] != ["catch"]:
            return None  # f(…) 换行 { … }：一条调用语句，后面跟一个裸语句块
        if head[-1:] != ["catch"]:
            self.function_bodies.add(body)
        return opener

    def _arrow_scope(self, arrow):
        if self.texts[arrow + 1] == "{":
            self.function_bodies.add(arrow + 1)
        if self.texts[arrow - 1] != ")":
            return Scope(arrow - 1, self._body_end(arrow + 1), self._opaque_names(arrow - 1, arrow))
        opener = self.match[arrow - 1]
        return Scope(opener, self._body_end(arrow + 1), self._opaque_names(opener + 1, arrow - 1))

    def _body_end(self, start):
        return self.match[start] if self.texts[start] == "{" else self._expression_end(start) - 1

    def _opaque_names(self, start, end):
        """形参表 / 解构模式里绑定的名字：值从外面来，追不到。"""
        names = {}
        for a, b in self._split(start, end):
            a += self.texts[a] == SPREAD
            if self.texts[a + 1] == ":":   # { 键: 模式 }
                a += 2
            if self.texts[a] in ("{", "["):
                names.update(self._opaque_names(a + 1, self.match[a]))
            elif a < b:
                names[self.texts[a]] = [Definition(a, 0, 0, None, False)]
        return names

    def _scopes_around(self, k):
        """包住词 k 的作用域，从内到外。"""
        return (scope for scope in reversed(self.scopes) if scope.start <= k <= scope.end)

    def _owner(self, name, k):
        """词 k 处的 name 是哪个作用域声明的；脚本里没声明过（全局）返回 None。"""
        return next((scope for scope in self._scopes_around(k) if name in scope.names), None)

    def _find_declarations(self):
        for k, text in enumerate(self.texts):
            if self.kinds[k] != WORD or self._is_property(k):
                continue
            name = k + 1
            if text in ("const", "let", "var") and (self.kinds[name] == WORD or self.texts[name] in ("{", "[")):
                self._declare(next(self._scopes_around(k)).names, name)
            elif text == "function" and self.kinds[name] == WORD:
                end = k if self.texts[k - 1] == "async" else self.match[self.match[name + 1] + 1] + 1
                next(self._scopes_around(k)).names[self.texts[name]] = [Definition(name, k, end, None, True)]

    def _declare(self, names, target):
        """登记一条 const / let / var 里的每个名字。"""
        while True:
            after = self._skip(target)
            if self.kinds[target] == WORD and self.texts[after] == "=":
                names.setdefault(self.texts[target], [])  # 初值由 _find_assignments 统一补上
            else:                                         # 解构、循环变量、没给初值
                names.update(self._opaque_names(target, after))
            if self.texts[after] == "=":
                after = self._expression_end(after + 1)
            if self.texts[after] != ",":
                return
            target = after + 1

    def _find_assignments(self):
        """X = …（含声明的初值）和 X.key = …，记到声明 X 的那个作用域。"""
        for k, name in enumerate(self.texts):
            if self.kinds[k] != WORD or self._is_property(k):
                continue
            is_member = self.texts[k + 1] == "." and self.kinds[k + 2] == WORD
            operator = k + 3 if is_member else k + 1
            if self.texts[operator] not in ASSIGNMENTS:
                continue
            owner = self._owner(name, k)
            if owner is None:
                continue
            # 比终点而不是比作用域本身：形参、循环变量和它们的函数体 / 循环体是两个作用域，收在同一个 }，算同一层
            settled = (self.texts[operator] == "=" and self._starts_statement(k)
                       and next(self._scopes_around(k)).end == owner.end)
            owner.names[name].append(Definition(k, operator + 1, self._expression_end(operator + 1),
                                                self.texts[k + 2] if is_member else None, settled))

    def _starts_statement(self, k):
        return self.texts[k - 1] in (";", "}", "") or k - 1 in self.blocks or self._breaks_before(k)

    # ---- 求值 ----

    def _values(self, start, end, resolving=frozenset()):
        """表达式 [start, end) 可能取到的值；追不到的是 UNKNOWN。"""
        while self.texts[start] == "(" and self.match[start] == end - 1:
            start, end = start + 1, end - 1
        logical, k = [], start
        while k < end:
            text = self.texts[k]
            if text == "=>":
                return [Value(start, end, resolving)]
            if text == "?":
                return (self._values(k + 1, self.match[k], resolving)
                        + self._values(self.match[k] + 1, end, resolving))
            if text in ("||", "&&", "??"):
                logical.append(k)
            k = self._skip(k)
        if not logical:
            return self._operand_values(start, end, resolving)
        found = []
        for a, b in zip([start] + [k + 1 for k in logical], logical + [end]):
            found += self._values(a, b, resolving)
        return found

    def _operand_values(self, start, end, resolving):
        """不含三元 / 逻辑运算的一段：字面量、变量，或以 .key / [key] / (…) 结尾的一串。"""
        last = end - 1
        opener = self.match.get(last, last)
        if start >= end:
            return [UNKNOWN]
        if start == last and self.kinds[start] == WORD:
            return self._variable_values(start, resolving)
        if start == last or opener == start or self.texts[start] == "function":
            return [Value(start, end, resolving)]
        if self.texts[last] == ")":
            return self._call_values(start, opener, end, resolving)
        if self.texts[last] == "]":
            return self._member_values(start, opener, self._key(opener), resolving)
        if self._is_property(last):
            return self._member_values(start, last - 1, self.texts[last], resolving)
        return [UNKNOWN]

    def _variable_values(self, k, resolving):
        """变量在词 k 处可能的值：从最近一次肯定生效的赋值算起，连同之后所有可能生效的。"""
        owner = self._owner(self.texts[k], k)
        if owner is None:
            return [Value(k, k + 1, resolving)]  # undefined / null 这类字面量，或没声明过的全局
        live = []                                # [(赋值, [之后的 X.key = …])]
        for definition in owner.names[self.texts[k]]:
            settled = definition.settled and definition.end <= k
            if definition.key is not None:
                for _, patches in live:
                    patches.append(definition._replace(settled=settled))
            elif definition.at not in resolving:
                live = ([] if settled else live) + [(definition, [])]
        found = []
        for definition, patches in live:
            for value in self._values(definition.start, definition.end, resolving | {definition.at}):
                found.append(value._replace(patches=value.patches + tuple(patches)))
        return found or [UNKNOWN]

    def _call_values(self, start, opener, end, resolving):
        callee, arguments = self.texts[start:opener], self._split(opener + 1, end - 1)
        if callee == ["Object", ".", "assign"]:
            return [Value(start, end, resolving)]
        if callee == ["Object", ".", "freeze"] and arguments:
            return self._values(*arguments[0], resolving)
        return [value for function in self._values(start, opener, resolving) for value in self._returned(function)]

    def _returned(self, function):
        """调用同脚本里的函数得到的值；不是函数、async、生成器都看不出。"""
        if self.texts[function.start] == "function":
            body = self.match[self.texts.index("(", function.start)] + 1
        else:
            body = self._skip(function.start) + 1
            if function.end <= body or self.texts[body - 1] != "=>":
                return [UNKNOWN]
        if self.texts[body] != "{":
            return self._values(body, function.end, function.resolving)
        found, k = [], body + 1
        while k < self.match[body]:
            if self.texts[k] == "return":
                found += self._values(k + 1, self._expression_end(k + 1), function.resolving)
            k = self.match[k] + 1 if k in self.function_bodies else k + 1
        return found or [UNKNOWN]

    def _member_values(self, start, end, key, resolving):
        found, is_given = self._lookup_all(self._values(start, end, resolving), key)
        return found if is_given else found + [UNKNOWN]

    def _lookup_all(self, values, key):
        """几个可能的对象合起来看 key：可能取到的值，以及是不是每一个都一定给了它。"""
        found, is_given = [], True
        for value in values:
            more, given = self._lookup(value, key)
            found += more
            is_given = is_given and given
        return found, is_given

    def _lookup(self, value, key):
        """value.key 可能取到的值，以及 key 是不是一定给了。key 是 None（下标算不出来）时每一项都算。"""
        found, is_given = [], False
        for name, start, end, is_certain in self._entries(value):
            if name == SPREAD:
                more, is_certain = self._lookup_all(self._values(start, end, value.resolving), key)
            elif key is None or name == key:
                more = self._values(start, end, value.resolving)
            else:
                continue
            found = more if is_certain and key is not None else found + more  # 一定生效的盖过写在前面的
            is_given = is_given or is_certain
        return found, is_given

    def _entries(self, value):
        """对象的 (键, 值起点, 值终点, 是否一定生效)，按先后；展开的键是 SPREAD。"""
        entries = []
        if self.texts[value.start:value.start + 3] == ["Object", ".", "assign"]:  # 每个实参等于一次展开
            entries = [(SPREAD, a, b, True) for a, b in self._split(value.start + 4, value.end - 1)]
        elif self.texts[value.start] == "{":
            entries = [self._entry(a, b) for a, b in self._split(value.start + 1, value.end - 1)]
        return entries + [(patch.key, patch.start, patch.end, patch.settled) for patch in value.patches]

    def _entry(self, start, end):
        if self.texts[start] == SPREAD:
            return SPREAD, start + 1, end, True
        after = self._skip(start)
        if after < end and self.texts[after] == ":":
            return self._key(start), after + 1, end, True
        return self._key(start), start, start + 1, True  # 简写 { model }：值就是同名变量

    def _key(self, k):
        """对象的键或下标 [ … ] 的文字；算不出来是 None。"""
        if self.texts[k] == "[":
            return self._text(Value(k + 1, self.match[k]))
        return self._text(Value(k, k + 1)) if self.kinds[k] == STRING else self.texts[k]

    def _text(self, value):
        """字符串字面量（含没有 ${…} 的模板）的内容；不是就是 None。"""
        if self.kinds[value.start] == STRING and value.end == value.start + 1:
            return self.texts[value.start][1:-1]
        if self.texts[value.start] == TEMPLATE_OPEN and value.end == value.start + 2:
            return self.source[self.offsets[value.start] + 1:self.offsets[value.start + 1]]
        return None

    def _is_blank(self, value):
        """undefined / null / 空串 / 纯空白。看不出来的不算。"""
        text = self._text(value)
        if text is None:
            return self.texts[value.start:value.end] in (["undefined"], ["null"])
        return not text.strip()

    # ---- 判定 ----

    def _global_uses(self, name):
        """name 作为 Workflow 全局函数出现的词：不算 x.name、对象键、方法名，也不算脚本自己声明的同名变量。"""
        return [k for k, text in enumerate(self.texts)
                if text == name and not self._is_property(k) and not self._is_member_name(k)
                and self._owner(name, k) is None]

    def _is_member_name(self, k):
        parent = self.parents[k]
        in_object = parent >= 0 and self.texts[parent] == "{" and parent not in self.blocks
        if in_object and self.texts[k - 1] in ("{", ","):
            return self.texts[k + 1] in (":", "(")
        # 类里的方法、async / get 方法：name(…) 后面直接跟函数体
        return self.texts[k + 1] == "(" and self.match[k + 1] + 1 in self.function_bodies

    def _arguments(self, k):
        """词 k 处直接调用的实参；没有直接调用（别名、当回调传）返回空。"""
        opener = k + 2 if self.texts[k + 1] == "?." else k + 1
        return self._split(opener + 1, self.match[opener]) if self.texts[opener] == "(" else []

    def _picks_model(self, arguments, exempt_types):
        if len(arguments) < 2 or self.texts[arguments[0][0]] == SPREAD:  # agent(...xs, {…})：数不出 {…} 是第几个
            return False
        options = self._values(*arguments[1])
        models, has_model = self._lookup_all(options, "model")
        types, has_type = self._lookup_all(options, "agentType")
        return ((has_model and not any(self._is_blank(model) for model in models))
                or (has_type and all(self._text(name) in exempt_types for name in types)))
