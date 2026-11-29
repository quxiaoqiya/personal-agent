"""Example capabilities for general-purpose goal planning."""

from __future__ import annotations

from collections import defaultdict
from csv import DictReader, Error as CsvError
from decimal import MAX_EMAX, MIN_EMIN, Decimal, InvalidOperation, localcontext
from io import StringIO
import re
from typing import Any, Mapping

from .compiler import Capability
from .markdown import markdown_text


def _category(value: Any) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError("Expense category must be non-empty text")
    return value.strip()


def _amount(value: Any) -> Decimal:
    if not isinstance(value, str):
        raise ValueError("Expense amount must be a finite decimal string")
    try:
        amount = Decimal(value.strip())
    except InvalidOperation as exc:
        raise ValueError("Expense amount must be a finite decimal string") from exc
    if not amount.is_finite():
        raise ValueError("Expense amount must be a finite decimal string")
    return amount


def _sum_exact(amounts: list[Decimal]) -> Decimal:
    # Nonzero inputs determine the precision needed for an exact total.
    nonzero = [amount for amount in amounts if amount]
    if not nonzero:
        return Decimal(0)
    min_exponent = min(amount.as_tuple().exponent for amount in nonzero)
    max_adjusted = max(amount.adjusted() for amount in nonzero)
    precision = max_adjusted - min_exponent + len(str(len(nonzero))) + 1
    # A very large exponent difference would expand the result in memory.
    if precision > 10_000:
        raise ValueError("Expense amounts span too many decimal positions to total exactly")
    with localcontext() as context:
        context.prec = precision
        context.Emax = MAX_EMAX
        context.Emin = MIN_EMIN
        return sum(nonzero[1:], nonzero[0])


def _parse_expense_csv(inputs: Mapping[str, Any]) -> list[dict[str, str]]:
    source = inputs["expense.csv"]
    if not isinstance(source, str):
        raise ValueError("Expense CSV must be text")
    reader = DictReader(StringIO(source.removeprefix("\ufeff"), newline=""), strict=True)
    rows = []
    try:
        field_names = [name.strip() for name in (reader.fieldnames or [])]
        if not {"category", "amount"}.issubset(field_names):
            raise ValueError("Expense CSV requires category and amount columns")
        if "" in field_names or len(field_names) != len(set(field_names)):
            raise ValueError("Expense CSV column names must be non-empty and unique")
        reader.fieldnames = field_names
        for record in reader:
            if None in record:
                raise ValueError(f"Expense CSV row {reader.line_num} has extra cells")
            try:
                category = _category(record["category"])
                amount = _amount(record["amount"])
            except ValueError as exc:
                raise ValueError(f"Expense CSV row {reader.line_num}: {exc}") from exc
            rows.append({"category": category, "amount": str(amount)})
    except CsvError as exc:
        raise ValueError(f"Malformed expense CSV at line {reader.line_num}: {exc}") from exc
    return rows


def _group_expenses(inputs: Mapping[str, Any]) -> list[dict[str, Any]]:
    rows = inputs["expense.rows"]
    if not isinstance(rows, list):
        raise ValueError("Expense rows must be a list")
    amounts_by_category: dict[str, list[Decimal]] = defaultdict(list)
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError("Each expense row must contain a category and an amount")
        amounts_by_category[_category(row.get("category"))].append(_amount(row.get("amount")))
    return [
        {"category": category, "amount": str(_sum_exact(amounts)), "count": len(amounts)}
        for category, amounts in sorted(amounts_by_category.items(), key=lambda item: (item[0].casefold(), item[0]))
    ]


def _render_expenses(inputs: Mapping[str, Any]) -> str:
    totals = inputs["expense.totals"]
    if not isinstance(totals, list):
        raise ValueError("Expense totals must be a list")
    lines = ["# 费用汇总", ""]
    if not totals:
        return "\n".join([*lines, "没有费用记录。", ""])
    lines.extend(["| 类别 | 笔数 | 合计 |", "|---|---:|---:|"])
    amounts: list[Decimal] = []
    entry_count = 0
    seen = set()
    for group in totals:
        if not isinstance(group, dict):
            raise ValueError("Each expense total must contain category, amount and count")
        category = _category(group.get("category"))
        if category in seen:
            raise ValueError("Expense totals must contain one entry per category")
        seen.add(category)
        amount = _amount(group.get("amount"))
        count = group.get("count")
        if type(count) is not int or count <= 0:
            raise ValueError("Expense category count must be a positive integer")
        amounts.append(amount)
        entry_count += count
        safe_category = markdown_text(category).replace("|", r"\|")
        lines.append(f"| {safe_category} | {count} | {amount} |")
    lines.append(f"| 总计 | {entry_count} | {_sum_exact(amounts)} |")
    return "\n".join([*lines, ""])


_ACTION = re.compile(
    r"^\s*(?:(?:[-*+]|\d+[.)])\s+)?(?:\[[ xX]\]\s+)?(?:TODO|行动项)\s*[:：]\s*(\S.*)$",
    re.IGNORECASE,
)


def _extract_meeting_items(inputs: Mapping[str, Any]) -> list[str]:
    notes = inputs["meeting.notes"]
    if not isinstance(notes, str):
        raise ValueError("Meeting notes must be text")
    actions = []
    for line in notes.splitlines():
        match = _ACTION.match(line)
        if match:
            actions.append(match[1].strip())
    return actions


def _render_meeting_items(inputs: Mapping[str, Any]) -> str:
    items = inputs["meeting.items"]
    if not isinstance(items, list) or any(not isinstance(item, str) or not item.strip() for item in items):
        raise ValueError("Meeting action items must be a list of non-empty text entries")
    lines = ["# 会议行动项", ""]
    if not items:
        lines.append("未找到明确标记的行动项。")
    for item in items:
        lines.append(f"- {markdown_text(item)}")
    return "\n".join([*lines, ""])


CAPABILITIES = (
    Capability(
        "expense.parse_csv", 1, ("expense.csv",), "expense.rows", _parse_expense_csv,
        description="读取费用 CSV 的类别与金额。Parse expense category and decimal amount from CSV.",
    ),
    Capability(
        "expense.group_totals", 1, ("expense.rows",), "expense.totals", _group_expenses,
        description="按类别汇总金额和笔数。Sum expense amounts and counts by category.",
    ),
    Capability(
        "expense.render_report", 1, ("expense.totals",), "expense.report", _render_expenses,
        description="将费用分类汇总输出为 Markdown。Render a Markdown expense summary.",
        aliases=("费用汇总", "消费汇总", "expense summary"),
    ),
    Capability(
        "meeting.extract_actions", 1, ("meeting.notes",), "meeting.items", _extract_meeting_items,
        description="从会议记录提取明确标记的行动项。Extract explicit TODO items from meeting notes.",
    ),
    Capability(
        "meeting.render_report", 1, ("meeting.items",), "meeting.report", _render_meeting_items,
        description="将会议行动项输出为 Markdown。Render a Markdown list of meeting action items.",
        aliases=("会议行动项", "meeting action items"),
    ),
)
