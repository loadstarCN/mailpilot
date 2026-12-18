"""项目模板只支持数据插值、条件和有界循环。管理站点使用独立的模板环境。"""

import json
from functools import lru_cache

from jinja2 import Template, TemplateError, meta, nodes
from jinja2.runtime import LoopContext
from jinja2.sandbox import ImmutableSandboxedEnvironment

MAX_BODY = 512_000
MAX_SUBJECT = 500
MAX_VARS = 128_000


class InvalidTemplate(ValueError):
    pass


class MailEnvironment(ImmutableSandboxedEnvironment):
    def is_safe_callable(self, obj):
        return False

    def is_safe_attribute(self, obj, attr, value):
        return isinstance(obj, LoopContext) and attr in {
            "index",
            "index0",
            "first",
            "last",
            "length",
        }

    def getitem(self, obj, argument):
        # 禁止在 JSON 键缺失时回退到 Python 方法或内部属性。
        if isinstance(obj, dict) or (
            isinstance(obj, (list, tuple, str)) and isinstance(argument, int)
        ):
            try:
                return obj[argument]
            except (LookupError, TypeError):
                pass
        return self.undefined(obj=obj, name=argument)

    def getattr(self, obj, attribute):
        # user.items 等字段只能取 JSON 数据，不能取到字典的方法。
        if isinstance(obj, dict):
            return self.getitem(obj, attribute)
        return super().getattr(obj, attribute)


def _bounded_items(value):
    if not isinstance(value, (list, tuple, dict)) or len(value) > 256:
        raise InvalidTemplate("循环只能遍历不超过 256 项的数组或对象")
    return value


def _environment(html: bool) -> MailEnvironment:
    env = MailEnvironment(autoescape=html)
    env.globals.clear()
    env.filters = {
        name: env.filters[name]
        for name in (
            "default",
            "d",
            "upper",
            "lower",
            "trim",
            "length",
            "capitalize",
            "title",
            "e",
            "escape",
        )
    }
    env.filters["_items"] = _bounded_items
    env.tests = {
        name: env.tests[name]
        for name in (
            "defined",
            "undefined",
            "none",
            "boolean",
            "true",
            "false",
            "number",
            "string",
        )
    }
    return env


_HTML = _environment(True)
_TEXT = _environment(False)
_ALLOWED = (
    nodes.Template,
    nodes.Output,
    nodes.TemplateData,
    nodes.Name,
    nodes.Const,
    nodes.Getitem,
    nodes.Getattr,
    nodes.If,
    nodes.For,
    nodes.Compare,
    nodes.Operand,
    nodes.And,
    nodes.Or,
    nodes.Not,
    nodes.CondExpr,
    nodes.Filter,
    nodes.Test,
    nodes.Tuple,
    nodes.List,
)


@lru_cache(maxsize=64)
def _compile(source: str, html: bool) -> Template:
    try:
        source_size = len(source.encode("utf-8"))
    except UnicodeError as exc:
        raise InvalidTemplate("模板包含无效字符") from exc
    if source_size > MAX_BODY or "\x00" in source:
        raise InvalidTemplate("模板过长或包含无效字符")
    env = _HTML if html else _TEXT
    try:
        tree = env.parse(source)
        loops = []
        for count, node in enumerate(tree.find_all(nodes.Node), 1):
            if count > 1024 or not isinstance(node, _ALLOWED):
                raise InvalidTemplate("模板过于复杂或包含不支持的语法")
            if isinstance(node, nodes.Name) and node.name in {"self", "super"}:
                raise InvalidTemplate("模板只能访问公开数据字段")
            if (
                isinstance(node, nodes.Const)
                and isinstance(node.value, str)
                and "\x00" in node.value
            ):
                raise InvalidTemplate("模板包含无效字符")
            if isinstance(node, nodes.Getattr) and node.attr.startswith("_"):
                raise InvalidTemplate("模板只能访问公开数据字段")
            if isinstance(node, (nodes.Filter, nodes.Test)):
                allowed = env.filters if isinstance(node, nodes.Filter) else env.tests
                if node.name.startswith("_") or node.name not in allowed:
                    raise InvalidTemplate("模板使用了不支持的过滤器或测试")
            if isinstance(node, nodes.For):
                if node.recursive or node.find(nodes.For) or len(loops) >= 8:
                    raise InvalidTemplate("不支持循环嵌套、递归或超过 8 个循环")
                loops.append(node)
        for loop in loops:
            loop.iter = nodes.Filter(loop.iter, "_items", [], [], None, None).set_lineno(
                loop.lineno
            )
        code = env.compile(tree)
        return env.template_class.from_code(env, code, env.globals, None)
    except InvalidTemplate:
        raise
    except (
        TemplateError,
        RecursionError,
        OverflowError,
        SyntaxError,
        ValueError,
        TypeError,
    ) as exc:
        raise InvalidTemplate("模板语法错误或过于复杂") from exc


def validate_source(source: str, *, html: bool) -> str:
    _compile(source, html)
    return source


def template_fields(subject: str, body_html: str, body_text: str | None) -> list[str]:
    """提取顶层变量名仅作提示，仍允许默认值和可选变量。先应用相同的语法边界。"""
    fields = set()
    for source, html in ((subject, False), (body_html, True), (body_text, False)):
        if not source:
            continue
        validate_source(source, html=html)
        env = _HTML if html else _TEXT
        fields.update(meta.find_undeclared_variables(env.parse(source)))
    return sorted(fields)


def _render(source: str, variables: dict, *, html=False, limit=MAX_BODY) -> str:
    chunks = []
    size = 0
    try:
        for part in _compile(source, html).generate(variables):
            size += len(part.encode("utf-8")) if html or limit != MAX_SUBJECT else len(part)
            if "\x00" in part:
                raise InvalidTemplate("渲染结果包含无效字符")
            if size > limit:
                raise InvalidTemplate("渲染结果过长")
            chunks.append(part)
    except InvalidTemplate:
        raise
    except (
        TemplateError,
        TypeError,
        ValueError,
        RecursionError,
        OverflowError,
        LookupError,
    ) as exc:
        raise InvalidTemplate("模板变量无效或渲染失败") from exc
    return "".join(chunks)


def validate_variables(variables: dict | list) -> None:
    try:
        payload = json.dumps(variables, allow_nan=False, ensure_ascii=False).encode("utf-8")
    except (TypeError, ValueError, RecursionError) as exc:
        raise InvalidTemplate("变量必须为有效 JSON") from exc
    if len(payload) > MAX_VARS or b"\\u0000" in payload:
        raise InvalidTemplate("变量超过 128 KB 或包含无效字符")


def render_message(subject: str, body_html: str, body_text: str | None, variables: dict):
    validate_variables(variables)
    title = _render(subject, variables, limit=MAX_SUBJECT)
    if not title.strip() or any(ch in title for ch in "\r\n\x00"):
        raise InvalidTemplate("渲染后的主题不能为空或包含换行")
    html = _render(body_html, variables, html=True)
    text = _render(body_text, variables) if body_text else None
    if not html.strip() and not (text or "").strip():
        raise InvalidTemplate("渲染结果需要正文")
    return title, html, text
