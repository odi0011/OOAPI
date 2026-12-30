"""PostgreSQL wallet changes, independent of expiring usage and audit records."""

def ensure(conn):
    """Freeze the opening snapshot and attach the trigger without a write gap."""
    raw = conn.raw
    raw.execute("SELECT pg_advisory_xact_lock(76124, 301)")
    if raw.execute("SELECT to_regclass('wallet_journal')").fetchone()[0]:
        if not raw.execute("""SELECT 1 FROM pg_trigger WHERE tgrelid='users'::regclass
                            AND tgname='odai_wallet_change' AND tgenabled IN ('O','A')""").fetchone():
            raise RuntimeError("Wallet journal trigger unavailable")
        return
    raw.execute("SET LOCAL lock_timeout = '5s'")
    raw.execute("LOCK TABLE users IN SHARE ROW EXCLUSIVE MODE")
    raw.execute("""
        CREATE TABLE wallet_journal (
            id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
            user_id bigint NOT NULL, source text NOT NULL, reference bigint,
            before_units numeric(30,0) NOT NULL, delta_units numeric(30,0) NOT NULL,
            after_units numeric(30,0) NOT NULL, created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            CHECK (after_units=before_units+delta_units), UNIQUE(source, reference)
        );
        CREATE INDEX wallet_journal_user ON wallet_journal(user_id,id);
        INSERT INTO wallet_journal(user_id,source,reference,before_units,delta_units,after_units)
        SELECT id,'opening',id,0,round(balance_od::text::numeric*100000000),
               round(balance_od::text::numeric*100000000) FROM users;
        CREATE FUNCTION odai_record_wallet_change() RETURNS trigger LANGUAGE plpgsql AS $$
        DECLARE
            prior numeric := 0;
            current_units numeric := round(NEW.balance_od::text::numeric*100000000);
            event_name text := 'opening';
            event_id bigint := NEW.id;
        BEGIN
            IF TG_OP = 'UPDATE' THEN
                prior := round(OLD.balance_od::text::numeric*100000000);
                event_name := coalesce(nullif(current_setting('odai.wallet_source', true),''),'unattributed');
                event_id := nullif(current_setting('odai.wallet_reference', true),'')::bigint;
                PERFORM set_config('odai.wallet_source','',true), set_config('odai.wallet_reference','',true);
                IF prior=current_units THEN RETURN NEW; END IF;
            END IF;
            INSERT INTO wallet_journal(user_id,source,reference,before_units,delta_units,after_units)
            VALUES (NEW.id,event_name,event_id,prior,current_units-prior,current_units);
            RETURN NEW;
        END $$;
        CREATE TRIGGER odai_wallet_change AFTER INSERT OR UPDATE OF balance_od ON users
        FOR EACH ROW EXECUTE FUNCTION odai_record_wallet_change();
    """)


def tag(conn, source, reference):
    if getattr(conn, "postgres", False):
        conn.execute("""SELECT set_config('odai.wallet_source',?,true),
                        set_config('odai.wallet_reference',?,true)""", (source, str(reference)))


def check(conn):
    """Audit the retained chain, independently of historical log retention."""
    row = conn.raw.execute("""
        WITH chain AS (
            SELECT *, lag(after_units) OVER (PARTITION BY user_id ORDER BY id) AS prior,
                   lead(id) OVER (PARTITION BY user_id ORDER BY id) AS following
            FROM wallet_journal
        )
        SELECT count(id), count(*) FILTER (WHERE
               (prior IS NULL AND (source!='opening' OR before_units!=0))
               OR (prior IS NOT NULL AND (source='opening' OR prior!=before_units))
               OR after_units!=before_units+delta_units),
               count(*) FILTER (WHERE source='unattributed' OR reference IS NULL),
               count(*) FILTER (WHERE uid IS NOT NULL AND
                   (id IS NULL OR (following IS NULL AND after_units!=round(balance_od::text::numeric*100000000))))
        FROM chain FULL JOIN (SELECT id AS uid,balance_od FROM users) u ON uid=user_id
    """).fetchone()
    return dict(zip(("events","broken_links","unattributed","balance_mismatches"), row))
