"""Fail-closed MySQL SELECT subset; database grants remain an independent boundary."""

import hashlib
import math
import re
from dataclasses import dataclass

import sqlglot
from sqlglot import exp
from sqlglot.dialects.mysql import MySQL
from sqlglot.tokens import TokenType

from mysql_ai.errors import ToolError
from mysql_ai.sql_positions import PositionedMySQLParser, source_offset

# An allowlist intentionally excludes table functions, user variables, hints and commands.
ALLOWED_NODES = frozenset(
    "Select From Table Identifier Column Star Alias TableAlias Join Where Group Having Order "
    "Ordered Limit Offset Literal Null Boolean Paren Subquery Distinct And Or Not EQ NEQ GT "
    "GTE LT LTE Is In Exists Between Like ILike Add Sub Mul Div IntDiv Mod Neg Tuple Placeholder "
    "Case If Count Sum Avg Min Max Coalesce Abs Round Ceil Floor Upper Lower Length "
    "Trim RegexpLike Substring Concat Cast DataType DataTypeParam Date DateAdd DateSub DateDiff "
    "CurrentDate CurrentTimestamp Extract Interval Var Year Month Day TimeToStr "
    "StrToDate TimestampTrunc DateTrunc TsOrDsToDate Nullif".split()
)
SAFE_VARS = frozenset({"DAY", "WEEK", "MONTH", "QUARTER", "YEAR", "HOUR", "MINUTE", "SECOND"})
BLOCKED_CLAUSES = {
    exp.Select: ("operation_modifiers", "into", "hint", "locks"),
    exp.Table: ("pivots", "hints", "version", "sample"),
}
OUT_OF_SCOPE = "SQL 超出支持的只读语法范围。"
FORBIDDEN = re.compile(r"/\*|--|#|@|\x00|\\|__mysql_ai_param_", re.IGNORECASE | re.ASCII)


@dataclass(frozen=True)
class QueryPlan:
    sql: str
    params: dict
    fingerprint: str


class QueryGenerator(MySQL.Generator):
    def regexplike_sql(self, expression):
        if expression.args.get("flag") or expression.args.get("full_match"):
            return self.function_fallback_sql(expression)
        # Keep the two-operand predicate usable on servers without REGEXP_LIKE().
        # Group both operands because function arguments can themselves be predicates.
        return f"(({self.sql(expression.this)}) REGEXP ({self.sql(expression.expression)}))"


def reject(message: str) -> None:
    raise ToolError("SQL_REJECTED", message)


def reject_at(message: str, sql: str, node: str, offset: int) -> None:
    line = sql.count("\n", 0, offset) + 1
    column = offset - sql.rfind("\n", 0, offset)
    raise ToolError(
        "SQL_REJECTED",
        f"{message} 节点 {node}，第 {line} 行，第 {column} 列。",
        node=node,
        position={"line": line, "column": column, "offset": offset},
    )


def node_violation(node, params, allowed_databases):
    if type(node).__name__ not in ALLOWED_NODES:
        return node, OUT_OF_SCOPE
    if isinstance(node, exp.Exists) and not isinstance(node.this.unnest(), exp.Select):
        return node.this.unnest(), "EXISTS 仅支持 SELECT 子查询。"
    if isinstance(node, exp.Identifier) and (len(node.name) > 64 or "\x00" in node.name):
        return node, OUT_OF_SCOPE
    if isinstance(node, (exp.Table, exp.Column)):
        if node.catalog:
            return node.args["catalog"], OUT_OF_SCOPE
        if node.db and node.db not in allowed_databases:
            return node.args["db"], "SQL 引用了未允许的数据库。"
    if isinstance(node, exp.Table) and not isinstance(node.this, exp.Identifier):
        return node.this if isinstance(node.this, exp.Expression) else node, OUT_OF_SCOPE
    blocked_args = BLOCKED_CLAUSES.get(type(node), ())
    for key in blocked_args:
        if clause := node.args.get(key):
            child = clause[0] if isinstance(clause, list) else clause
            return child if isinstance(child, exp.Expression) else node, OUT_OF_SCOPE
    if isinstance(node, exp.Var) and str(node.this).upper() not in SAFE_VARS:
        return node, OUT_OF_SCOPE
    if isinstance(node, exp.Placeholder) and (
        not isinstance(node.this, str) or node.this not in params
    ):
        return node, "请使用 :name 占位符，并在 params 中提供同名参数。"
    return None


def prepare_query(sql: str, params: dict | None, allowed_databases: list[str]) -> QueryPlan:
    if not isinstance(sql, str) or not sql.strip() or len(sql.encode("utf-8")) > 65536:
        reject("SQL 为空或超过 64 KiB。")
    # Conservative by design: also rejects these sequences inside quoted literals.
    # Bind such string values as parameters instead of weakening the lexer boundary.
    if match := FORBIDDEN.search(sql):
        kind = {
            "/*": "Comment",
            "--": "Comment",
            "#": "Comment",
            "@": "Variable",
            "\x00": "NullByte",
            "\\": "Backslash",
        }.get(match[0], "ReservedMarker")
        reject_at("SQL 含有受限标记，字符串值可通过参数传入。", sql, kind, match.start())
    params = {} if params is None else params
    if not isinstance(params, dict) or len(params) > 128:
        reject("params 必须是最多 128 个标量参数的对象。")
    for key, value in params.items():
        if not isinstance(key, str) or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{0,47}", key):
            reject("参数名必须由字母开头，且仅包含字母、数字、下划线。")
        if type(value) not in (str, int, float, bool, type(None)):
            reject("仅支持字符串、数字、布尔值和 null 参数。")
        if isinstance(value, float) and not math.isfinite(value):
            reject("不支持非有限浮点参数。")
        if isinstance(value, str) and len(value.encode("utf-8")) > 65536:
            reject("单个参数超过 64 KiB。")
        if type(value) is int and not -(2**63) <= value < 2**64:
            reject("大整数请使用字符串参数。")
    try:
        dialect = MySQL()
        tokens = dialect.tokenize(sql)
        trees = PositionedMySQLParser(dialect=dialect, error_level=sqlglot.ErrorLevel.RAISE).parse(
            tokens, sql
        )
        tree = trees[0]
        if tree is None:
            reject_at("仅支持单条 SELECT。", sql, "EmptyStatement", tokens[0].start)
        if not isinstance(tree, (exp.Select, exp.SetOperation)):
            reject_at("仅支持单条 SELECT。", sql, type(tree).__name__, tokens[0].start)
        nodes = list(tree.walk())
        if len(nodes) > 2000:
            reject("SQL 过于复杂。")
        used = set()
        first = None
        for node in nodes:
            if violation := node_violation(node, params, allowed_databases):
                rejected, message = violation
                offset = source_offset(rejected, tokens)
                if first is None or offset < first[0]:
                    first = (offset, type(rejected).__name__, message)
            elif isinstance(node, exp.Placeholder):
                used.add(node.this)
        if first:
            offset, kind, message = first
            reject_at(message, sql, kind, offset)
        if len(trees) != 1:
            index = next(
                i for i, token in enumerate(tokens) if token.token_type == TokenType.SEMICOLON
            )
            token = tokens[min(index + 1, len(tokens) - 1)]
            kind = type(trees[1]).__name__ if trees[1] else "EmptyStatement"
            reject_at("仅支持单条 SELECT。", sql, kind, token.start)
        if used != set(params):
            reject("params 中含有 SQL 未使用的参数。")

        # Replace typed placeholders only; never interpolate values into the SQL text.
        def marker(node):
            if isinstance(node, exp.Placeholder):
                return exp.Var(this=f"__mysql_ai_param_{node.this}__")
            return node

        generator = QueryGenerator(dialect=dialect, unsupported_level=sqlglot.ErrorLevel.RAISE)
        compiled = generator.generate(tree.transform(marker))
        compiled = compiled.replace("%", "%%")
        for name in used:
            compiled = compiled.replace(f"__mysql_ai_param_{name}__", f"%({name})s")
        # Hash a literal-free shape, never SQL or parameter values in logs.
        normalized = tree.transform(
            lambda node: exp.Placeholder() if isinstance(node, exp.Literal) else node
        ).sql(dialect="mysql")
        fingerprint = hashlib.sha256(normalized.encode("utf-8")).hexdigest()
        return QueryPlan(compiled, params, fingerprint)
    except ToolError:
        raise
    except Exception as exc:
        raise ToolError("SQL_UNSUPPORTED", "SQL 无法按支持的 MySQL 语法解析。") from exc
