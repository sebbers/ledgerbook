"""Database-level guarantees, so the invariants hold even for writes that skip the Django layer.

* ledger_check_entry_balanced: a DEFERRABLE INITIALLY DEFERRED constraint trigger. It runs at
  COMMIT, after all lines of an entry have been inserted, and rejects an entry with fewer than
  two lines or with debits != credits.
* ledger_forbid_mutation: posted entries, lines, period closes and audit events are append-only.
* ledger_check_period_open: no entry (or line on an entry) dated on or before the latest close.
* ledger_check_close_forward: a new close must be later than every existing close.
* ledger_guard_account_update: an account's type/contra flag can't change once it has lines.
"""

from django.db import migrations

FORWARD = r"""
CREATE FUNCTION ledger_check_entry_balanced() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
    v_entry_id bigint;
    v_lines int;
    v_debits bigint;
    v_credits bigint;
BEGIN
    IF TG_TABLE_NAME = 'ledger_journalentry' THEN
        v_entry_id := NEW.id;
    ELSE
        v_entry_id := NEW.entry_id;
    END IF;

    SELECT count(*), coalesce(sum(debit_cents), 0), coalesce(sum(credit_cents), 0)
      INTO v_lines, v_debits, v_credits
      FROM ledger_journalline
     WHERE entry_id = v_entry_id;

    IF v_lines < 2 THEN
        RAISE EXCEPTION 'journal entry % has % line(s); at least 2 are required', v_entry_id, v_lines
            USING ERRCODE = 'check_violation';
    END IF;
    IF v_debits <> v_credits THEN
        RAISE EXCEPTION 'journal entry % is unbalanced: debits % <> credits %',
            v_entry_id, v_debits, v_credits
            USING ERRCODE = 'check_violation';
    END IF;
    RETURN NULL;
END;
$$;

CREATE CONSTRAINT TRIGGER ledger_entry_balanced
    AFTER INSERT ON ledger_journalentry
    DEFERRABLE INITIALLY DEFERRED
    FOR EACH ROW EXECUTE FUNCTION ledger_check_entry_balanced();

CREATE CONSTRAINT TRIGGER ledger_line_balanced
    AFTER INSERT ON ledger_journalline
    DEFERRABLE INITIALLY DEFERRED
    FOR EACH ROW EXECUTE FUNCTION ledger_check_entry_balanced();

CREATE FUNCTION ledger_forbid_mutation() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION '% rows are append-only (attempted %); post a reversing entry instead',
        TG_TABLE_NAME, TG_OP
        USING ERRCODE = 'restrict_violation';
END;
$$;

CREATE TRIGGER ledger_journalentry_immutable
    BEFORE UPDATE OR DELETE ON ledger_journalentry
    FOR EACH ROW EXECUTE FUNCTION ledger_forbid_mutation();
CREATE TRIGGER ledger_journalline_immutable
    BEFORE UPDATE OR DELETE ON ledger_journalline
    FOR EACH ROW EXECUTE FUNCTION ledger_forbid_mutation();
CREATE TRIGGER ledger_periodclose_immutable
    BEFORE UPDATE OR DELETE ON ledger_periodclose
    FOR EACH ROW EXECUTE FUNCTION ledger_forbid_mutation();
CREATE TRIGGER ledger_auditevent_immutable
    BEFORE UPDATE OR DELETE ON ledger_auditevent
    FOR EACH ROW EXECUTE FUNCTION ledger_forbid_mutation();

CREATE FUNCTION ledger_check_period_open() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
    v_date date;
    v_closed_through date;
BEGIN
    IF TG_TABLE_NAME = 'ledger_journalentry' THEN
        v_date := NEW.entry_date;
    ELSE
        SELECT entry_date INTO v_date FROM ledger_journalentry WHERE id = NEW.entry_id;
    END IF;
    SELECT max(closed_through) INTO v_closed_through FROM ledger_periodclose;
    IF v_closed_through IS NOT NULL AND v_date <= v_closed_through THEN
        RAISE EXCEPTION 'period is closed through %; cannot post an entry dated %',
            v_closed_through, v_date
            USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
END;
$$;

CREATE TRIGGER ledger_journalentry_period_open
    BEFORE INSERT ON ledger_journalentry
    FOR EACH ROW EXECUTE FUNCTION ledger_check_period_open();
CREATE TRIGGER ledger_journalline_period_open
    BEFORE INSERT ON ledger_journalline
    FOR EACH ROW EXECUTE FUNCTION ledger_check_period_open();

CREATE FUNCTION ledger_check_close_forward() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
    v_closed_through date;
BEGIN
    SELECT max(closed_through) INTO v_closed_through FROM ledger_periodclose;
    IF v_closed_through IS NOT NULL AND NEW.closed_through <= v_closed_through THEN
        RAISE EXCEPTION 'already closed through %; a new close must be later', v_closed_through
            USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
END;
$$;

CREATE TRIGGER ledger_periodclose_forward
    BEFORE INSERT ON ledger_periodclose
    FOR EACH ROW EXECUTE FUNCTION ledger_check_close_forward();

CREATE FUNCTION ledger_guard_account_update() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF (NEW.type, NEW.is_contra, NEW.normal_balance)
           IS DISTINCT FROM (OLD.type, OLD.is_contra, OLD.normal_balance)
       AND EXISTS (SELECT 1 FROM ledger_journalline WHERE account_id = OLD.id) THEN
        RAISE EXCEPTION 'account % has postings; its type and normal balance are fixed', OLD.code
            USING ERRCODE = 'restrict_violation';
    END IF;
    RETURN NEW;
END;
$$;

CREATE TRIGGER ledger_account_guard
    BEFORE UPDATE ON ledger_account
    FOR EACH ROW EXECUTE FUNCTION ledger_guard_account_update();
"""

REVERSE = r"""
DROP TRIGGER IF EXISTS ledger_account_guard ON ledger_account;
DROP TRIGGER IF EXISTS ledger_periodclose_forward ON ledger_periodclose;
DROP TRIGGER IF EXISTS ledger_journalline_period_open ON ledger_journalline;
DROP TRIGGER IF EXISTS ledger_journalentry_period_open ON ledger_journalentry;
DROP TRIGGER IF EXISTS ledger_auditevent_immutable ON ledger_auditevent;
DROP TRIGGER IF EXISTS ledger_periodclose_immutable ON ledger_periodclose;
DROP TRIGGER IF EXISTS ledger_journalline_immutable ON ledger_journalline;
DROP TRIGGER IF EXISTS ledger_journalentry_immutable ON ledger_journalentry;
DROP TRIGGER IF EXISTS ledger_line_balanced ON ledger_journalline;
DROP TRIGGER IF EXISTS ledger_entry_balanced ON ledger_journalentry;
DROP FUNCTION IF EXISTS ledger_guard_account_update();
DROP FUNCTION IF EXISTS ledger_check_close_forward();
DROP FUNCTION IF EXISTS ledger_check_period_open();
DROP FUNCTION IF EXISTS ledger_forbid_mutation();
DROP FUNCTION IF EXISTS ledger_check_entry_balanced();
"""


class Migration(migrations.Migration):
    dependencies = [("ledger", "0001_initial")]
    operations = [migrations.RunSQL(FORWARD, REVERSE)]
