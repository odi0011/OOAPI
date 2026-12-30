CREATE TABLE odai_schema(version bigint PRIMARY KEY);
CREATE FUNCTION round(double precision, integer) RETURNS double precision
LANGUAGE sql IMMUTABLE STRICT PARALLEL SAFE
AS $$ SELECT round($1::numeric, $2)::double precision $$;

CREATE FUNCTION instr(text,text) RETURNS integer
LANGUAGE sql IMMUTABLE STRICT PARALLEL SAFE AS $$ SELECT strpos($1,$2) $$;
CREATE FUNCTION json_extract(jsonb,text) RETURNS text
LANGUAGE sql IMMUTABLE STRICT PARALLEL SAFE
AS $$ SELECT $1 #>> string_to_array(substr($2,3),'.') $$;
CREATE FUNCTION json_valid(text) RETURNS boolean
LANGUAGE sql IMMUTABLE STRICT PARALLEL SAFE AS $$ SELECT $1 IS JSON $$;
CREATE FUNCTION json_type(text,text) RETURNS text
LANGUAGE sql IMMUTABLE STRICT PARALLEL SAFE
AS $$ SELECT CASE WHEN $1 IS JSON THEN json_typeof($1::json #> string_to_array(substr($2,3),'.')) END $$;
CREATE FUNCTION json_extract(text,text) RETURNS text
LANGUAGE sql IMMUTABLE STRICT PARALLEL SAFE
AS $$ SELECT nullif($1,'')::json #>> string_to_array(substr($2,3),'.') $$;
CREATE FUNCTION meter_known(text) RETURNS integer
LANGUAGE sql IMMUTABLE STRICT PARALLEL SAFE
AS $$ SELECT CASE WHEN $1 IS JSON THEN
        CASE json_extract($1, '$.meter.known') WHEN 'true' THEN 1 WHEN '1' THEN 1 ELSE 0 END
    ELSE 0 END $$;
CREATE FUNCTION json_number(text,text) RETURNS double precision
LANGUAGE sql IMMUTABLE STRICT PARALLEL SAFE
AS $$ SELECT CASE WHEN pg_input_is_valid(json_extract($1,$2),'double precision')
                   THEN json_extract($1,$2)::double precision END $$;

CREATE FUNCTION odai_ownership() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF TG_NAME = 'platform_claim' THEN
        INSERT INTO platform_ownership VALUES (NEW.aid,NEW.owner) ON CONFLICT DO NOTHING;
    ELSIF TG_NAME = 'host_user_disabled' THEN
        UPDATE hosting SET stopped=1 WHERE owner=NEW.id AND shared=1;
    ELSIF TG_NAME = 'host_user_deleted' THEN
        DELETE FROM accounts WHERE id IN (SELECT aid FROM hosting WHERE owner=OLD.id AND shared=1);
        RETURN OLD;
    ELSIF TG_NAME = 'host_first_admin' THEN
        UPDATE hosting SET owner=NEW.id WHERE owner IS NULL;
    ELSIF TG_NAME = 'notice_audit_change' THEN
        INSERT INTO notices(recipient,kind,title,body) VALUES(NEW.id,NEW.content_audit,'','');
    END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER platform_claim AFTER INSERT ON hosting FOR EACH ROW
    WHEN (NEW.shared=0 AND NEW.owner IS NOT NULL) EXECUTE FUNCTION odai_ownership();
CREATE TRIGGER host_user_disabled AFTER UPDATE OF enabled ON users FOR EACH ROW
    WHEN (NEW.enabled=0) EXECUTE FUNCTION odai_ownership();
CREATE TRIGGER host_user_deleted BEFORE DELETE ON users FOR EACH ROW EXECUTE FUNCTION odai_ownership();
CREATE TRIGGER host_first_admin AFTER INSERT ON users FOR EACH ROW
    WHEN (NEW.role='superadmin') EXECUTE FUNCTION odai_ownership();
CREATE TRIGGER notice_audit_change AFTER UPDATE OF content_audit ON users FOR EACH ROW
    WHEN (NEW.content_audit<>OLD.content_audit) EXECUTE FUNCTION odai_ownership();

-- Derive only the fields used by list filters. Raw snapshots remain immutable
-- text in the original table; a receipt reconciliation updates the same row.
CREATE FUNCTION odai_facet_fields(raw text) RETURNS jsonb
LANGUAGE plpgsql IMMUTABLE PARALLEL SAFE AS $$
DECLARE a jsonb;
BEGIN
    a := nullif(raw, '')::jsonb;
    RETURN jsonb_strip_nulls(jsonb_build_object(
        'group_name', a->'group_name', 'key_name', a->'key_name',
        'key_prefix', a->'key_prefix', 'native_label', a->'native_label',
        'client', a->'client', 'username', a->'username',
        'avatar', a->'avatar', 'native_icon', a->'native_icon', 'group_apps', a->'group_apps'));
EXCEPTION WHEN data_exception THEN
    RETURN '{}'::jsonb;
END $$;
CREATE TABLE odai_log_index(
    log_id bigint PRIMARY KEY REFERENCES gateway_usage_logs(id) ON DELETE CASCADE,
    fields jsonb NOT NULL, known integer NOT NULL
);
INSERT INTO odai_log_index
    SELECT id, odai_facet_fields(archive_json), coalesce(meter_known(price_snapshot),0)
    FROM gateway_usage_logs;
CREATE FUNCTION odai_log_changed() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    INSERT INTO odai_log_index VALUES
        (NEW.id, odai_facet_fields(NEW.archive_json), coalesce(meter_known(NEW.price_snapshot),0))
    ON CONFLICT(log_id) DO UPDATE SET fields=excluded.fields, known=excluded.known;
    RETURN NEW;
END $$;
CREATE TRIGGER odai_log_changed AFTER INSERT OR UPDATE OF archive_json,price_snapshot
    ON gateway_usage_logs FOR EACH ROW EXECUTE FUNCTION odai_log_changed();
ANALYZE odai_log_index;
