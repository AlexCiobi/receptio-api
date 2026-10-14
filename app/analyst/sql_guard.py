"""What SQL the Analyst may run.

The model writes the SQL, so it is untrusted text. This is the first of the
three walls described in migrations/0019_analyst.sql, and the one that keeps a
query from re-pointing `analyst.business_id` with `set_config`: the role and
the read-only transaction cannot stop that, because `set_config` is a function
every role may call.

The query that runs is the one sqlglot prints back from the tree it checked,
never the model's original text, so nothing the parser read differently from
Postgres can slip past.
"""

from __future__ import annotations

import re

import sqlglot
from sqlglot import exp

#: Rows a query may return. One more is fetched to know it was cut.
MAX_ROWS = 1000

#: The views of schema `analyst` (migrations/0019_analyst.sql).
VIEWS = frozenset(
    {
        "business",
        "contacts",
        "services",
        "staff",
        "appointments",
        "conversations",
        "messages",
        "calls",
        "outbound_messages",
        "reviews",
        "invoices",
    }
)

#: Functions sqlglot does not know by class, allowed by name. Everything known
#: by class (COUNT, DATE_TRUNC, ROUND, window functions...) is plain SQL.
ALLOWED_ANONYMOUS = frozenset(
    {
        "age", "array_length", "array_position", "array_to_string", "bool_and",
        "cardinality", "char_length", "date_bin", "date_part", "every", "exp",
        "format", "generate_series", "initcap", "isfinite", "jsonb_array_elements",
        "jsonb_array_length", "jsonb_extract_path_text", "justify_days",
        "justify_hours", "log", "lpad", "make_date", "make_timestamp",
        "make_timestamptz", "mode", "num_nonnulls", "num_nulls", "octet_length",
        "percentile_disc", "pi", "position", "random", "regexp_match",
        "regexp_matches", "regr_slope", "rpad", "sign", "starts_with", "strpos",
        "string_to_array", "timezone", "to_date", "to_number", "translate", "trunc",
    }
)

#: Never, whatever the parser called them: the last check on the printed SQL.
_FORBIDDEN = re.compile(
    r"\b(set_config|current_setting|query_to_xml\w*|table_to_xml\w*|cursor_to_xml\w*|"
    r"pg_\w+|dblink\w*|lo_\w+|xpath\w*|txid_\w+|setseed)\s*\(",
    re.IGNORECASE,
)


class Rejected(ValueError):
    """The query is not allowed; the message says why, for the model to fix it."""


def check(sql: str) -> str:
    """The query to run, or `Rejected`."""
    text = (sql or "").strip().rstrip(";").strip()
    if not text:
        raise Rejected("Interogarea e goală.")
    try:
        statements = sqlglot.parse(text, read="postgres")
    except sqlglot.errors.ParseError as e:
        raise Rejected(f"SQL invalid: {str(e).splitlines()[0]}") from None
    statements = [s for s in statements if s is not None]
    if len(statements) != 1:
        raise Rejected("O singură interogare SELECT, fără `;` între ele.")
    tree = statements[0]
    if not isinstance(tree, exp.Query):
        raise Rejected("Doar SELECT (sau WITH ... SELECT). Nimic nu se scrie sau nu se modifică.")

    ctes = {cte.alias_or_name.lower() for cte in tree.find_all(exp.CTE)}
    for node in tree.walk():
        if isinstance(node, (exp.Command, exp.Insert, exp.Update, exp.Delete, exp.Merge, exp.Create, exp.Drop, exp.Alter)):
            raise Rejected("Doar citire: interogarea conține o comandă care scrie sau modifică.")
        if isinstance(node, exp.Lock):
            raise Rejected("Fără FOR UPDATE / FOR SHARE.")
        if isinstance(node, exp.Into):
            raise Rejected("Fără SELECT INTO.")
        if isinstance(node, exp.Table) and node.name:
            schema = (node.db or "").lower()
            name = node.name.lower()
            if node.catalog or schema not in ("", "analyst"):
                raise Rejected(f"Tabelul `{node.sql()}` nu e disponibil. Folosește doar vederile: {', '.join(sorted(VIEWS))}.")
            if schema == "" and name in ctes:
                continue
            if name not in VIEWS and not isinstance(node.this, exp.Func):
                raise Rejected(f"Vederea `{name}` nu există. Vederi disponibile: {', '.join(sorted(VIEWS))}.")
        if isinstance(node, exp.Anonymous):
            name = (node.name or "").lower()
            if name not in ALLOWED_ANONYMOUS:
                raise Rejected(f"Funcția `{name}` nu e permisă.")

    printed = tree.sql(dialect="postgres", comments=False)
    if not _small_limit(tree):
        # The query's own ORDER BY survives the wrap in practice (a plain
        # subquery scan), and the cap holds whatever LIMIT it asked for.
        printed = f"SELECT * FROM ({printed}) AS q LIMIT {MAX_ROWS + 1}"
    if _FORBIDDEN.search(printed):
        raise Rejected("Interogarea folosește o funcție de sistem care nu e permisă.")
    return printed


def _small_limit(tree: exp.Expression) -> bool:
    """Whether the query already says LIMIT n with n within the cap."""
    limit = tree.args.get("limit")
    value = limit.expression if isinstance(limit, exp.Limit) else None
    return isinstance(value, exp.Literal) and value.is_int and int(value.this) <= MAX_ROWS + 1
