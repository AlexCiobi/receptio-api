"""The Analyst's SQL guard: what an owner's question may and may not run."""

import pytest

from app.analyst.sql_guard import MAX_ROWS, Rejected, check

ALLOWED = [
    "select count(*) from appointments",
    "select * from analyst.contacts",
    "SELECT date_trunc('month', starts_at at time zone 'Europe/Bucharest') m, count(*) filter (where status = 'no_show') "
    "FROM appointments WHERE starts_at >= now() - interval '90 days' GROUP BY 1 ORDER BY 1",
    "with prev as (select contact_id, count(*) n from appointments group by 1) "
    "select c.name, p.n from contacts c join prev p on p.contact_id = c.id order by p.n desc",
    "select extract(dow from starts_at)::int, age(now(), created_at), percentile_cont(0.5) within group (order by duration_s) from calls group by 1, 2",
    "select * from generate_series(current_date - 6, current_date, interval '1 day') g(day)",
    "select line, round(100.0 * count(*) / nullif(sum(count(*)) over (), 0), 1) from calls group by line;",
    "select name from contacts where id in (select contact_id from appointments where status = 'cancelled')",
]

REFUSED = [
    "select set_config('analyst.business_id', '00000000-0000-0000-0000-000000000000', true)",
    "select count(*) from contacts where set_config('analyst.business_id', 'x', true) is not null",
    "select current_setting('analyst.business_id')",
    "select pg_sleep(10)",
    "select pg_read_file('/etc/passwd')",
    "select query_to_xml('select 1', true, true, '')",
    "select dblink('host=x', 'select 1')",
    "select 1; select 2",
    "select * from public.businesses",
    "select whatsapp_token from businesses",
    "select * from auth.users",
    "select * from pg_catalog.pg_roles",
    "select * from analyst_threads",
    "insert into contacts (name) values ('x')",
    "update contacts set name = 'x'",
    "delete from contacts",
    "drop view analyst.contacts",
    "copy contacts to stdout",
    "select * from contacts for update",
    "select * into tmp from contacts",
    "",
    "select from where",
]


@pytest.mark.parametrize("sql", ALLOWED)
def test_allowed(sql):
    assert check(sql).upper().startswith(("SELECT", "WITH"))


@pytest.mark.parametrize("sql", REFUSED)
def test_refused(sql):
    with pytest.raises(Rejected):
        check(sql)


def test_rows_are_capped_whatever_limit_was_asked():
    assert check("select * from contacts").endswith(f"LIMIT {MAX_ROWS + 1}")
    assert check("select * from contacts limit 100000").endswith(f"LIMIT {MAX_ROWS + 1}")
    assert check("select * from contacts limit 20").endswith("LIMIT 20")


def test_what_runs_is_the_checked_tree_not_the_original_text():
    # A comment cannot hide a second statement or a function from the check.
    printed = check("select count(*) from contacts -- ; select pg_sleep(1)")
    assert "pg_sleep" not in printed
