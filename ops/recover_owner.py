"""Host-only owner password recovery. Requires a protected database role."""

import argparse
from getpass import getpass
import re
import sys
from uuid import uuid4

import psycopg2

from backend.accounts import Accounts, Refused, digest, password_hash
from backend.events import AuditAction
from backend.store import Store


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--operator", required=True)
    parser.add_argument("--reason", required=True, choices=("forgotten_password", "security_incident"))
    parser.add_argument("--password-stdin", action="store_true", help="Read twice from a protected pipe")
    args = parser.parse_args()
    if not re.fullmatch(r"[\w.@-]{1,64}", args.operator):
        parser.error("Invalid operator identifier")
    if args.password_stdin == sys.stdin.isatty():
        parser.error("Use an interactive terminal or --password-stdin with a protected pipe")
    read = (lambda _: sys.stdin.readline().rstrip("\r\n")) if args.password_stdin else getpass
    password = read("New owner password: ")
    confirmed = read("Confirm password: ")
    request_id = uuid4()
    try:
        with Store().database() as connection:
            accounts = Accounts(connection, request_id, lock=True)
            accounts.target = accounts.one("SELECT * FROM users WHERE store_id=%s AND role='owner' FOR UPDATE",
                                           accounts.store_id)
            if not accounts.target or password != confirmed or not 8 <= len(password) <= 128:
                accounts.audit(AuditAction.OWNER_RECOVERED, Refused(422, "invalid_request", "无法恢复"))
                return 1
            uid = accounts.target["id"]
            accounts.execute("""INSERT INTO owner_recoveries(request_id,store_id,user_id,operator_name,reason)
                                VALUES (%s,%s,%s,%s,%s)""", str(request_id), accounts.store_id, uid,
                             args.operator, args.reason)
            accounts.target = accounts.one("UPDATE users SET password_hash=%s,version=version+1 WHERE id=%s RETURNING *",
                                           password_hash(password), uid)
            accounts.revoke_credentials(uid)
            accounts.execute("DELETE FROM login_attempts WHERE attempt_key=%s", digest(accounts.target["username_key"]))
            accounts.execute("""UPDATE owner_transfer_requests SET status='cancelled',resolved_at=now()
                                WHERE owner_id=%s AND status='pending'""", uid)
            accounts.audit(AuditAction.OWNER_RECOVERED)
    except psycopg2.Error:
        print(f"Recovery failed. Request {request_id}", file=sys.stderr)
        return 1
    print(f"Owner password updated. Request {request_id}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
