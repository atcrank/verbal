"""
WS54 Phase 5: Pure, testable builders for encrypted PostgreSQL (`hostssl`),
least-privilege `reason_worker` role SQL, private CA/server TLS cert commands,
and multi-node peer `.env.node.<id>` / `reason-docker.service` profiles.

Single-host `fabric_deploy.py` deployments remain completely unchanged unless
these cluster tasks are explicitly invoked.
"""

from __future__ import annotations

import re


def _validate_pg_identifier(name: str, label: str) -> str:
    if not re.fullmatch(r"[a-zA-Z_][a-zA-Z0-9_]{0,62}", name):
        raise ValueError(f"Invalid PostgreSQL identifier for {label}: {name!r}")
    return name


def build_pg_hba_cluster_snippet(
    allowed_cidrs: list[str],
    *,
    worker_role: str = "reason_worker",
    admin_role: str = "verbal_user",
    db_name: str = "verbal_db_ws54_50f728a",
) -> str:
    """
    Generates a strict `pg_hba.conf` snippet enforcing TLS (`hostssl`) + `scram-sha-256`
    for remote cluster peers and rejecting unencrypted remote TCP connections.
    """
    _validate_pg_identifier(worker_role, "worker_role")
    _validate_pg_identifier(admin_role, "admin_role")
    _validate_pg_identifier(db_name, "db_name")
    if not allowed_cidrs:
        raise ValueError("allowed_cidrs must contain at least one CIDR (e.g. '192.168.1.0/24').")

    lines = [
        "# --- WS54 Cluster TLS Access Control ---",
        "local   all             all                                     peer",
        f"host    {db_name:<24} {admin_role:<16} 127.0.0.1/32            scram-sha-256",
        f"host    {db_name:<24} {admin_role:<16} ::1/128                 scram-sha-256",
        "hostnossl all           all                     0.0.0.0/0       reject",
        "hostnossl all           all                     ::/0            reject",
    ]
    for cidr in allowed_cidrs:
        clean_cidr = cidr.strip()
        if not clean_cidr or "/" not in clean_cidr:
            raise ValueError(f"Invalid CIDR entry: {cidr!r}")
        lines.append(
            f"hostssl {db_name:<24} {worker_role:<16} {clean_cidr:<23} scram-sha-256"
        )
    return "\n".join(lines) + "\n"


def build_worker_role_sql(
    *,
    worker_role: str = "reason_worker",
    worker_password: str,
    db_name: str = "verbal_db_ws54_50f728a",
) -> str:
    """
    Builds idempotent SQL creating/updating a least-privilege DML-only PostgreSQL role
    for remote compute nodes (no SUPERUSER, no CREATEDB, no CREATEROLE, no DDL).
    """
    _validate_pg_identifier(worker_role, "worker_role")
    _validate_pg_identifier(db_name, "db_name")
    if not worker_password or len(worker_password) < 8:
        raise ValueError("worker_password must be at least 8 characters.")
    escaped_pw = worker_password.replace("'", "''")

    return f"""-- WS54 least-privilege remote worker role (DML-only, zero DDL)
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = '{worker_role}') THEN
        CREATE ROLE {worker_role}
            NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT LOGIN
            PASSWORD '{escaped_pw}';
    ELSE
        ALTER ROLE {worker_role}
            WITH NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT LOGIN
            PASSWORD '{escaped_pw}';
    END IF;
END
$$;

REVOKE CREATE ON SCHEMA public FROM {worker_role};
GRANT CONNECT ON DATABASE {db_name} TO {worker_role};
GRANT USAGE ON SCHEMA public TO {worker_role};
GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO {worker_role};
GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO {worker_role};
ALTER DEFAULT PRIVILEGES IN SCHEMA public
    GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO {worker_role};
ALTER DEFAULT PRIVILEGES IN SCHEMA public
    GRANT USAGE, SELECT ON SEQUENCES TO {worker_role};
"""


def build_self_signed_tls_commands(
    *,
    ssl_dir: str = "/etc/reason/ssl",
    principal_host: str = "j3455.local",
    principal_ip: str | None = None,
    days: int = 825,
) -> str:
    """
    Builds shell commands to generate a private CA (`ca.crt`) and SAN-equipped PostgreSQL
    server certificate (`server.crt`/`server.key`) suitable for `sslmode=verify-full`.
    """
    san_entries = [f"DNS:{principal_host}"]
    if principal_ip:
        san_entries.append(f"IP:{principal_ip}")
    san_str = ",".join(san_entries)

    return "\n".join([
        f"mkdir -p {ssl_dir}",
        f"openssl req -new -x509 -days {days} -nodes -out {ssl_dir}/ca.crt -keyout {ssl_dir}/ca.key -subj '/CN=Reason-Cluster-CA'",
        f"openssl req -new -nodes -out {ssl_dir}/server.csr -keyout {ssl_dir}/server.key -subj '/CN={principal_host}' -addext 'subjectAltName={san_str}'",
        f"openssl x509 -req -in {ssl_dir}/server.csr -CA {ssl_dir}/ca.crt -CAkey {ssl_dir}/ca.key -CAcreateserial -out {ssl_dir}/server.crt -days {days} -extfile <(printf 'subjectAltName={san_str}\\n')",
        f"chmod 600 {ssl_dir}/ca.key {ssl_dir}/server.key",
        f"chmod 644 {ssl_dir}/ca.crt {ssl_dir}/server.crt",
    ])


def build_peer_env_content(
    *,
    node_id: str,
    principal_host: str,
    db_port: int = 5434,
    db_name: str = "verbal_db_ws54_50f728a",
    db_user: str = "reason_worker",
    db_password: str,
    cluster_secret: str,
    sslmode: str = "verify-full",
    sslrootcert: str = "/etc/reason/ssl/ca.crt",
    web_base_url: str = "",
    api_base_url: str = "",
) -> str:
    """Renders a `.env.node.<node_id>` configuration file for a WS54 peer compute node."""
    lines = [
        f"# WS54 Peer ComputeNode profile for '{node_id}'",
        f"REASON_NODE_ID={node_id}",
        f"REASON_CLUSTER_SECRET={cluster_secret}",
        f"DB_HOST={principal_host}",
        f"WS54_DB_PORT={db_port}",
        f"WS54_DB_NAME={db_name}",
        f"DB_USER={db_user}",
        f"DB_PASSWORD={db_password}",
        f"DB_SSLMODE={sslmode}",
        f"DB_SSLROOTCERT={sslrootcert}",
    ]
    if web_base_url:
        lines.append(f"REASON_WEB_BASE_URL={web_base_url}")
    if api_base_url:
        lines.append(f"REASON_API_BASE_URL={api_base_url}")
    return "\n".join(lines) + "\n"


def build_peer_docker_unit(
    *,
    app_dir: str,
    env_app_file: str,
    env_app_secrets: str,
    env_app_prod: str,
) -> str:
    """
    Renders `reason-docker.service` for a WS54 peer node: starts ONLY `sandbox` (and optional
    `grobid`)—never starts a duplicate local `db` or `db-ws54` PostgreSQL container.
    """
    return f"""[Unit]
Description=Reason Peer Docker Infrastructure (Sandbox, optional Grobid — Remote Principal DB)
After=network.target docker.service
Requires=docker.service
PartOf=reason.service

[Service]
Type=oneshot
RemainAfterExit=yes
WorkingDirectory={app_dir}
EnvironmentFile=-{env_app_file}
EnvironmentFile=-{env_app_secrets}
EnvironmentFile=-{env_app_prod}
ExecStart=/usr/bin/docker compose up -d --no-build --pull never sandbox
ExecStart=-/usr/bin/docker compose --profile academic up -d --no-build --pull never grobid
ExecStop=/usr/bin/docker compose stop

[Install]
WantedBy=multi-user.target reason.service
"""
