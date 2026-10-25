-- Sign-in and session checks without the all-powerful "system" identity (security plan P3.2).
--
-- Signing in happens before anyone is known. It now acts as "signin", with the typed email as
-- actor: it finds the account only through app.auth_lookup, a SECURITY DEFINER function owned by
-- cg_auth (a role with no login that may only read accounts), and may change only that account's
-- own counters, lockouts and sessions. A session check acts as "session", with the token's hash
-- as actor: it sees that one session and its account, nothing else. A bug in either path can no
-- longer read or change other accounts.

DO $$
BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'cg_auth') THEN
    CREATE ROLE cg_auth NOLOGIN;
  END IF;
END
$$;
GRANT USAGE ON SCHEMA app TO cg_auth;
GRANT SELECT ON app.users TO cg_auth;
CREATE POLICY users_auth_lookup ON app.users FOR SELECT TO cg_auth USING (true);

CREATE FUNCTION app.auth_lookup(p_email text) RETURNS SETOF app.users
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = app, pg_temp AS
$$ SELECT * FROM app.users WHERE email = lower(btrim(p_email)) $$;

-- Who may call it is set while the owner still owns it (ownership moves next).
REVOKE ALL ON FUNCTION app.auth_lookup(text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION app.auth_lookup(text) TO cg_app_rw;

-- The schema owner hands the function to cg_auth (it may, having created that role), then lets go
-- of the membership it needed for that. A new owner needs CREATE on the schema at that moment;
-- it is taken back at once, so cg_auth can never create anything itself.
GRANT CREATE ON SCHEMA app TO cg_auth;
DO $$
DECLARE granted boolean := NOT pg_has_role(current_user, 'cg_auth', 'SET');
BEGIN
  IF granted THEN
    EXECUTE format('GRANT cg_auth TO %I WITH SET TRUE', current_user);
  END IF;
  ALTER FUNCTION app.auth_lookup(text) OWNER TO cg_auth;
  IF granted THEN
    EXECUTE format('REVOKE cg_auth FROM %I', current_user);
  END IF;
END
$$;
REVOKE CREATE ON SCHEMA app FROM cg_auth;

CREATE FUNCTION app.cg_signin_user() RETURNS text LANGUAGE sql STABLE AS
$$ SELECT user_id FROM app.auth_lookup(app.cg_actor()) WHERE app.cg_role() = 'signin' $$;

-- signin: the one account the typed email names.
CREATE POLICY users_signin ON app.users FOR SELECT USING (app.cg_role() = 'signin' AND email = app.cg_actor());
CREATE POLICY users_signin_update ON app.users FOR UPDATE
  USING (app.cg_role() = 'signin' AND email = app.cg_actor()) WITH CHECK (app.cg_role() = 'signin' AND email = app.cg_actor());
CREATE POLICY login_failures_signin ON app.login_failures FOR ALL
  USING (user_id = app.cg_signin_user()) WITH CHECK (user_id = app.cg_signin_user());
CREATE POLICY sessions_signin ON app.sessions FOR ALL
  USING (user_id = app.cg_signin_user()) WITH CHECK (user_id = app.cg_signin_user());

-- session: one session, by its token's hash, and the account it belongs to.
CREATE POLICY sessions_session ON app.sessions FOR ALL
  USING (app.cg_role() = 'session' AND token_hash = app.cg_actor())
  WITH CHECK (app.cg_role() = 'session' AND token_hash = app.cg_actor());
CREATE POLICY users_session ON app.users FOR SELECT
  USING (app.cg_role() = 'session' AND user_id IN (SELECT user_id FROM app.sessions WHERE token_hash = app.cg_actor()));
