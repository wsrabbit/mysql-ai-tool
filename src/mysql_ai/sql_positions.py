"""Source anchors for policy diagnostics, including nodes SQLGlot leaves unpositioned."""

from functools import wraps

from sqlglot import exp
from sqlglot.dialects.mysql import MySQL


def _at_entry(parse, kind):
    """Remember the opening token of a clause, including when clauses are nested."""

    @wraps(parse)
    def located(self, *args, **kwargs):
        token = self._curr
        result = parse(self, *args, **kwargs)
        first = result[0] if isinstance(result, list) and result else result
        if token and isinstance(first, kind):
            first.meta.setdefault("policy_start", token.start)
            first.meta["policy_after"] = self._index
        return result

    return located


class PositionedMySQLParser(MySQL.Parser):
    _parse_select_query = _at_entry(MySQL.Parser._parse_select_query, exp.Select)
    _parse_with = _at_entry(MySQL.Parser._parse_with, exp.With)
    _parse_into = _at_entry(MySQL.Parser._parse_into, exp.Into)
    _parse_placeholder = _at_entry(MySQL.Parser._parse_placeholder, exp.Placeholder)
    _parse_window = _at_entry(MySQL.Parser._parse_window, exp.Window)
    _parse_unary = _at_entry(MySQL.Parser._parse_unary, exp.Expression)
    _parse_locks = _at_entry(MySQL.Parser._parse_locks, exp.Lock)
    _parse_table_hints = _at_entry(MySQL.Parser._parse_table_hints, exp.Expression)
    parse_set_operation = _at_entry(MySQL.Parser.parse_set_operation, exp.SetOperation)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._modifier_offsets = []

    def _match_texts(self, texts, advance=True):
        matched = super()._match_texts(texts, advance)
        if matched and advance and texts is self.OPERATION_MODIFIERS:
            self._modifier_offsets.append(self._prev.start)
        return matched

    def expression(self, *args, **kwargs):
        node = super().expression(*args, **kwargs)
        if self._prev and "start" not in node.meta:
            node.meta["policy_last_token"] = self._prev.start
        if isinstance(node, exp.Select):
            # The parser builds nested SELECTs inside-out and emits bare Var
            # nodes for their modifiers, so attach the consumed tokens in reverse.
            for modifier in reversed(node.args.get("operation_modifiers") or ()):
                modifier.meta["policy_start"] = self._modifier_offsets.pop()
        if isinstance(node, exp.Binary) and isinstance(node.this, exp.Expression):
            # Infix operators sit immediately after the parsed left operand.
            after_left = node.this.meta.get("policy_after")
            if after_left is not None and after_left < self._index and "start" not in node.meta:
                node.meta["policy_start"] = self._tokens[after_left].start
            node.meta["policy_after"] = self._index
        return node


def source_offset(node, tokens):
    if "policy_start" in node.meta:
        return node.meta["policy_start"]
    if "start" in node.meta:
        return node.meta["start"]
    # Some dialect rewrites synthesize nodes. Anchor their expression at the
    # earliest source-bearing token in the subtree, including zero-argument forms.
    offsets = (
        child.meta[key]
        for child in node.walk()
        for key in ("policy_start", "start", "policy_last_token")
        if key in child.meta
    )
    start = min(offsets, default=None)
    if start is not None:
        return start
    # SQLGlot can also synthesize leaf nodes when normalizing dialect syntax.
    # Such a leaf belongs to the source expression that produced it.
    return source_offset(node.parent, tokens) if node.parent else tokens[0].start
