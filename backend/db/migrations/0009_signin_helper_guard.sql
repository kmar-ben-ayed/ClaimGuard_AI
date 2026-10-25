-- app.cg_signin_user() is used by the sign-in policies of migration 0007, which every role reading
-- login_failures or sessions evaluates, including the schema owner's pg_dump. As a plain SQL
-- function it could be inlined and call app.auth_lookup (EXECUTE for the API only) for those
-- roles too, so backups failed. It now looks the account up only under the "signin" identity.
CREATE OR REPLACE FUNCTION app.cg_signin_user() RETURNS text LANGUAGE plpgsql STABLE AS
$$
BEGIN
  IF app.cg_role() IS DISTINCT FROM 'signin' THEN
    RETURN NULL;
  END IF;
  RETURN (SELECT user_id FROM app.auth_lookup(app.cg_actor()));
END
$$;
