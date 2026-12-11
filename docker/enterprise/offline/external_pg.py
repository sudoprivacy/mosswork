"""Write a DBA's psql bootstrap file from the offline signer's existing credentials."""

import argparse
import base64
import hashlib
import hmac
import json
import os
import re
import secrets
from pathlib import Path


def scram_verifier(password):
    # Issued passwords are hex ASCII, so SASLprep does not change them.
    if not isinstance(password, str) or not re.fullmatch("[0-9a-f]{64}", password):
        raise ValueError("Expected a database credential from the offline signer")
    salt = secrets.token_bytes(16)
    salted = hashlib.pbkdf2_hmac("sha256", password.encode("ascii"), salt, 4096)
    stored = hashlib.sha256(hmac.digest(salted, b"Client Key", "sha256")).digest()
    server = hmac.digest(salted, b"Server Key", "sha256")
    salt64, stored64, server64 = (
        base64.b64encode(v).decode("ascii") for v in (salt, stored, server)
    )
    return f"SCRAM-SHA-256$4096:{salt64}${stored64}:{server64}"


def write_bootstrap(authority, output):
    issued = json.loads(authority.read_bytes())
    if "customer_targets" in issued:
        raise ValueError("Customer-provided databases do not require bootstrap SQL")
    if issued["db"] == issued["im_db"]:
        raise ValueError("The two issued database credentials must be distinct")
    app, im = (scram_verifier(issued[key]) for key in ("db", "im_db"))
    sql = rf"""\set ON_ERROR_STOP on
\set ECHO none
BEGIN;
DO $check$
BEGIN
    IF EXISTS (SELECT FROM pg_catalog.pg_database WHERE datname IN ('mosswork','mosswork_im'))
       OR EXISTS (SELECT FROM pg_catalog.pg_roles WHERE rolname IN ('mosswork_app','im_app')) THEN
        RAISE EXCEPTION 'A target database or role already exists. Review the original installation.';
    END IF;
END
$check$;
CREATE ROLE mosswork_app NOLOGIN;
CREATE ROLE im_app NOLOGIN;
COMMIT;

CREATE DATABASE mosswork OWNER mosswork_app TEMPLATE template0 ALLOW_CONNECTIONS false;
CREATE DATABASE mosswork_im OWNER im_app TEMPLATE template0 ALLOW_CONNECTIONS false;
BEGIN;
REVOKE ALL ON DATABASE mosswork, mosswork_im FROM PUBLIC;
GRANT CONNECT ON DATABASE mosswork TO mosswork_app;
GRANT CONNECT ON DATABASE mosswork_im TO im_app;
ALTER DATABASE mosswork ALLOW_CONNECTIONS true;
ALTER DATABASE mosswork_im ALLOW_CONNECTIONS true;
COMMIT;

\connect mosswork
BEGIN;
REVOKE ALL ON SCHEMA public FROM PUBLIC;
GRANT USAGE, CREATE ON SCHEMA public TO mosswork_app;
COMMIT;
\connect mosswork_im
BEGIN;
REVOKE ALL ON SCHEMA public FROM PUBLIC;
GRANT USAGE, CREATE ON SCHEMA public TO im_app;
ALTER ROLE mosswork_app LOGIN PASSWORD '{app}';
ALTER ROLE im_app LOGIN PASSWORD '{im}';
COMMIT;
"""
    fd = os.open(output, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="ascii") as stream:
            stream.write(sql)
    except BaseException:
        output.unlink()
        raise


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("authority", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    write_bootstrap(args.authority, args.output)
