-- Row-level security on every app table (security plan P3.2 and P3.3).
--
-- The API tells the database who is acting, on every connection it hands out (db/connection.py):
--   claimguard.role    administrator | reviewer | auditor | system (the app's own jobs, sign-in checks)
--   claimguard.actor   the signed-in email (or the job's name)
--   claimguard.payers  payer ids this caller may see, comma-separated; empty means every payer
-- With no role set, every policy below shows nothing and allows nothing. FORCE applies the
-- policies to the tables' owner too; only a superuser (used for bootstrap only) bypasses them.
--
-- What this stops: a bug in one request handler reading or changing rows its caller's role may
-- not touch (an auditor's request writing, a reviewer's request changing accounts or rules).
-- What it does not stop: a compromised API, which can claim any role (documented limit).

CREATE FUNCTION app.cg_role() RETURNS text LANGUAGE sql STABLE AS
$$ SELECT coalesce(nullif(current_setting('claimguard.role', true), ''), 'none') $$;

CREATE FUNCTION app.cg_actor() RETURNS text LANGUAGE sql STABLE AS
$$ SELECT nullif(current_setting('claimguard.actor', true), '') $$;

-- NULL means every payer (one insurer, today's deployment).
CREATE FUNCTION app.cg_payers() RETURNS text[] LANGUAGE sql STABLE AS
$$ SELECT CASE WHEN coalesce(current_setting('claimguard.payers', true), '') = '' THEN NULL
               ELSE string_to_array(current_setting('claimguard.payers', true), ',') END $$;

CREATE FUNCTION app.cg_reads() RETURNS boolean LANGUAGE sql STABLE AS
$$ SELECT app.cg_role() IN ('administrator', 'reviewer', 'auditor', 'system') $$;
CREATE FUNCTION app.cg_reviews() RETURNS boolean LANGUAGE sql STABLE AS
$$ SELECT app.cg_role() IN ('administrator', 'reviewer', 'system') $$;
CREATE FUNCTION app.cg_administers() RETURNS boolean LANGUAGE sql STABLE AS
$$ SELECT app.cg_role() IN ('administrator', 'system') $$;

-- Accounts and sign-in: administrators and the system; everyone may read their own account.
ALTER TABLE app.users ENABLE ROW LEVEL SECURITY;
ALTER TABLE app.users FORCE ROW LEVEL SECURITY;
CREATE POLICY users_admin ON app.users FOR ALL USING (app.cg_administers()) WITH CHECK (app.cg_administers());
CREATE POLICY users_self ON app.users FOR SELECT USING (app.cg_reads() AND email = app.cg_actor());

DO $$
DECLARE t text;
BEGIN
  FOREACH t IN ARRAY ARRAY['sessions', 'login_failures', 'user_invitations', 'invitation_email_outbox'] LOOP
    EXECUTE format('ALTER TABLE app.%I ENABLE ROW LEVEL SECURITY', t);
    EXECUTE format('ALTER TABLE app.%I FORCE ROW LEVEL SECURITY', t);
    EXECUTE format('CREATE POLICY %I ON app.%I FOR ALL USING (app.cg_administers()) WITH CHECK (app.cg_administers())',
                   t || '_admin', t);
  END LOOP;
END $$;

-- Claims, uploads, review workflows and evidence: every role reads; reviewers write;
-- only administrators delete.
DO $$
DECLARE t text;
BEGIN
  FOREACH t IN ARRAY ARRAY['ingestion_state', 'ingestion_fingerprints', 'claim_workflow',
                           'evidence_documents', 'evidence_passages'] LOOP
    EXECUTE format('ALTER TABLE app.%I ENABLE ROW LEVEL SECURITY', t);
    EXECUTE format('ALTER TABLE app.%I FORCE ROW LEVEL SECURITY', t);
    EXECUTE format('CREATE POLICY %I ON app.%I FOR SELECT USING (app.cg_reads())', t || '_read', t);
    EXECUTE format('CREATE POLICY %I ON app.%I FOR INSERT WITH CHECK (app.cg_reviews())', t || '_insert', t);
    EXECUTE format('CREATE POLICY %I ON app.%I FOR UPDATE USING (app.cg_reviews()) WITH CHECK (app.cg_reviews())', t || '_update', t);
    EXECUTE format('CREATE POLICY %I ON app.%I FOR DELETE USING (app.cg_administers())', t || '_delete', t);
  END LOOP;
END $$;
-- Reviewers may remove a document they uploaded by mistake.
DROP POLICY evidence_documents_delete ON app.evidence_documents;
DROP POLICY evidence_passages_delete ON app.evidence_passages;
CREATE POLICY evidence_documents_delete ON app.evidence_documents FOR DELETE USING (app.cg_reviews());
CREATE POLICY evidence_passages_delete ON app.evidence_passages FOR DELETE USING (app.cg_reviews());

-- Claims, scoped by payer as well (P3.3): ready for several insurers sharing one database.
ALTER TABLE app.claims ENABLE ROW LEVEL SECURITY;
ALTER TABLE app.claims FORCE ROW LEVEL SECURITY;
CREATE POLICY claims_read ON app.claims FOR SELECT
  USING (app.cg_reads() AND (app.cg_payers() IS NULL OR payer_id = ANY (app.cg_payers())));
CREATE POLICY claims_insert ON app.claims FOR INSERT
  WITH CHECK (app.cg_reviews() AND (app.cg_payers() IS NULL OR payer_id = ANY (app.cg_payers())));
CREATE POLICY claims_update ON app.claims FOR UPDATE
  USING (app.cg_reviews() AND (app.cg_payers() IS NULL OR payer_id = ANY (app.cg_payers())))
  WITH CHECK (app.cg_reviews() AND (app.cg_payers() IS NULL OR payer_id = ANY (app.cg_payers())));
CREATE POLICY claims_delete ON app.claims FOR DELETE
  USING (app.cg_administers() AND (app.cg_payers() IS NULL OR payer_id = ANY (app.cg_payers())));

-- Rules and rule drafts: every role reads; only administrators change them.
DO $$
DECLARE t text;
BEGIN
  FOREACH t IN ARRAY ARRAY['rule_spec_revisions', 'active_rule_specs', 'rule_drafts'] LOOP
    EXECUTE format('ALTER TABLE app.%I ENABLE ROW LEVEL SECURITY', t);
    EXECUTE format('ALTER TABLE app.%I FORCE ROW LEVEL SECURITY', t);
    EXECUTE format('CREATE POLICY %I ON app.%I FOR SELECT USING (app.cg_reads())', t || '_read', t);
    EXECUTE format('CREATE POLICY %I ON app.%I FOR INSERT WITH CHECK (app.cg_administers())', t || '_insert', t);
    EXECUTE format('CREATE POLICY %I ON app.%I FOR UPDATE USING (app.cg_administers()) WITH CHECK (app.cg_administers())', t || '_update', t);
    EXECUTE format('CREATE POLICY %I ON app.%I FOR DELETE USING (app.cg_administers())', t || '_delete', t);
  END LOOP;
END $$;
