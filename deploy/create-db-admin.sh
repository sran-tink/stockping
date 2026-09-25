#!/usr/bin/env bash
# Create (or refresh) `stockping_admin`, a password-login DB role for
# viewing and managing the database from a laptop over an SSH tunnel
# (docs/operations.md, "Database access"). Safe to re-run, e.g. after a
# schema change adds a table.
#
#   sudo bash /opt/stockping/deploy/create-db-admin.sh
#
# The role can read everything and edit most tables, but the permissions
# enforce CLAUDE.md's hard constraints:
#   - transactions: SELECT and INSERT only, never UPDATE/DELETE/TRUNCATE
#     (append-only ledger)
#   - items: may INSERT every column except current_qty (stock only ever
#     changes through the ledger). Direct UPDATEs of current_qty are
#     already blocked by schema.sql's guard trigger.
# The bot itself keeps using the `stockping` role over the Unix socket.
# This role doesn't affect it.

set -euo pipefail
[[ $EUID -eq 0 ]] || { echo "run as root: sudo bash $0" >&2; exit 1; }
cd /

sudo -u postgres psql -v ON_ERROR_STOP=1 -q -d stockping <<'SQL'
DO $$ BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'stockping_admin') THEN
    CREATE ROLE stockping_admin LOGIN;
  END IF;
END $$;

GRANT CONNECT ON DATABASE stockping TO stockping_admin;
GRANT USAGE ON SCHEMA public TO stockping_admin;
GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO stockping_admin;
GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO stockping_admin;

REVOKE UPDATE, DELETE, TRUNCATE ON transactions FROM stockping_admin;
REVOKE INSERT ON items FROM stockping_admin;
GRANT INSERT (code, name, unit, reorder_threshold, is_active, aliases) ON items TO stockping_admin;

-- Self-test as the new role. Every statement matches no rows (WHERE false)
-- and the transaction is rolled back, so nothing is ever changed.
BEGIN;
SET LOCAL ROLE stockping_admin;
DO $$ BEGIN
  PERFORM count(*) FROM items;
  PERFORM count(*) FROM transactions;
  RAISE NOTICE 'ok   can read items and transactions';

  BEGIN
    UPDATE transactions SET qty = qty WHERE false;
    RAISE NOTICE 'FAIL transactions can be updated';
  EXCEPTION WHEN insufficient_privilege THEN
    RAISE NOTICE 'ok   transactions cannot be updated';
  END;

  BEGIN
    DELETE FROM transactions WHERE false;
    RAISE NOTICE 'FAIL transactions can be deleted';
  EXCEPTION WHEN insufficient_privilege THEN
    RAISE NOTICE 'ok   transactions cannot be deleted';
  END;

  BEGIN
    INSERT INTO items (code, name, unit, current_qty) SELECT 'x', 'x', 'x', 0 WHERE false;
    RAISE NOTICE 'FAIL items can be inserted with a current_qty';
  EXCEPTION WHEN insufficient_privilege THEN
    RAISE NOTICE 'ok   items cannot be inserted with a current_qty';
  END;
END $$;
ROLLBACK;
SQL

echo
echo "Set the password for stockping_admin (typed twice, not shown)."
echo "Pick a long one. Your DB client will ask for it."
sudo -u postgres psql -d stockping -c "\password stockping_admin"
echo "Done. Connect through an SSH tunnel: see docs/operations.md, 'Database access'."
