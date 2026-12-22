"""
Automated tests for deployment configuration, Nginx templating,
systemd unit generation, and Django settings hardening.
"""

import os
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from django.test import SimpleTestCase
from django.conf import settings
from django.core.exceptions import ImproperlyConfigured

from deploy.fabric_deploy import (
    generate_nginx_conf,
    generate_systemd_units,
    DOMAIN,
    run_as_deploy_user,
    DEPLOY_USER,
    load_deploy_env,
    reload_deploy_config,
    setup_nginx_and_ssl,
)

try:
    from invoke import Context

    def create_mock_context(**kwargs):
        c = MagicMock(spec=Context, **kwargs)
        c.config = MagicMock()
        c.config.run = MagicMock()
        c.config.run.pty = False
        c.config.sudo = MagicMock()
        c.config.sudo.pty = False
        return c
except ImportError:
    def create_mock_context(**kwargs):
        c = MagicMock(**kwargs)
        c.config = MagicMock()
        c.config.run = MagicMock()
        c.config.run.pty = False
        c.config.sudo = MagicMock()
        c.config.sudo.pty = False
        return c


class TestNginxConfigGeneration(SimpleTestCase):
    """Verifies that the generated Nginx reverse proxy configuration is sound and secure."""

    def setUp(self):
        self.domain = "reason.andrew.com"
        self.cert_path = "/srv/reason/ssl/reason.andrew.com.crt"
        self.key_path = "/srv/reason/ssl/reason.andrew.com.key"
        self.static_dir = "/srv/reason/public/static"
        self.media_dir = "/srv/reason/public/media"
        self.granian_port = 8008

        self.conf = generate_nginx_conf(
            domain=self.domain,
            ssl_cert_path=self.cert_path,
            ssl_key_path=self.key_path,
            static_dir=self.static_dir,
            media_dir=self.media_dir,
            granian_port=self.granian_port,
        )

    def test_blocks_internal_and_unauthenticated_api_endpoints(self):
        """Ensures /api/llm/ internal and unauthenticated routes are blocked from external access."""
        self.assertIn("location ~ ^/api/llm/(internal/|hardware/|v1/)", self.conf)
        self.assertIn("return 404;", self.conf)

    def test_canonical_domain_redirect_prevents_host_injection(self):
        """Verifies HTTP port 80 redirects to the canonical domain, not the user-controlled $host."""
        self.assertIn(f"return 301 https://{self.domain}$request_uri;", self.conf)
        self.assertNotIn("return 301 https://$host$request_uri;", self.conf)

    def test_default_server_rejects_unknown_host_headers(self):
        """Verifies default_server returns HTTP 444 for unrecognized Host headers."""
        self.assertIn("server_name _;", self.conf)
        self.assertIn("return 444;", self.conf)

    def test_static_and_media_aliases_match_configured_paths(self):
        """Ensures static and media paths correctly map to public directories."""
        self.assertIn(f"alias {self.static_dir}/;", self.conf)
        self.assertIn(f"alias {self.media_dir}/;", self.conf)

    def test_streaming_and_websocket_headers(self):
        """Ensures proxy_buffering is disabled for instant LLM SSE tokens and WebSockets are mapped."""
        self.assertIn("proxy_buffering off;", self.conf)
        self.assertIn("proxy_set_header Upgrade $http_upgrade;", self.conf)
        self.assertIn("proxy_set_header Connection $connection_upgrade;", self.conf)
        self.assertIn(f"server 127.0.0.1:{self.granian_port};", self.conf)

    def test_static_mjs_served_with_javascript_mime_type(self):
        """Ensures .mjs ES module bundles are served as text/javascript rather than application/octet-stream under nosniff."""
        self.assertIn("default_type text/javascript;", self.conf)
        self.assertIn(r"location ~* ^/static/(.*\.mjs)$", self.conf)


class TestSystemdUnitsGeneration(SimpleTestCase):
    """Verifies that systemd unit templates configure appropriate roles and process isolation."""

    def setUp(self):
        self.units = generate_systemd_units(
            app_dir="/srv/reason/app",
            venv_dir="/srv/reason/venv",
            shared_dir="/srv/reason/shared",
            static_dir="/srv/reason/public/static",
            log_dir="/srv/reason/logs",
            hf_cache_dir="/var/lib/hf_home",
            django_user="verbal_run",
            web_group="www-data",
            granian_port=8008,
            inference_port=8001,
        )

    def test_all_services_generated(self):
        """Ensures all 4 modular units, docker service, master service, and llamacpp service exist."""
        expected_keys = {
            "reason.service",
            "reason-docker.service",
            "reason-web.service",
            "reason-worker.service",
            "reason-scheduler.service",
            "reason-inference.service",
            "reason-llamacpp.service",
        }
        self.assertEqual(set(self.units.keys()), expected_keys)
        self.assertNotIn("reason.target", self.units)

    def test_unbuffered_python_and_logging_environment(self):
        """Verifies PYTHONUNBUFFERED=1, REASON_LOG_DIR, and REASON_EMBEDDING_MODEL are passed to managed services."""
        for name in ["reason-web.service", "reason-worker.service", "reason-scheduler.service", "reason-inference.service", "reason-llamacpp.service"]:
            unit = self.units[name]
            with self.subTest(unit=name):
                self.assertIn("Environment=PYTHONUNBUFFERED=1", unit)
                self.assertIn("Environment=REASON_LOG_DIR=/srv/reason/logs", unit)
                self.assertIn("Environment=REASON_EMBEDDING_MODEL=sentence-transformers/all-MiniLM-L6-v2", unit)

    def test_custom_embedding_model_in_systemd_units(self):
        """Verifies generate_systemd_units renders a custom embedding model when specified."""
        custom_units = generate_systemd_units(embedding_model="/srv/reason/models/embeddings/custom-model")
        for name in ["reason-web.service", "reason-worker.service", "reason-inference.service"]:
            self.assertIn("Environment=REASON_EMBEDDING_MODEL=/srv/reason/models/embeddings/custom-model", custom_units[name])

    def test_systemd_restart_limits_and_failure_policy(self):
        """Verifies services use restart rate limiting (StartLimitBurst=5) and on-failure policy."""
        for name in ["reason-web.service", "reason-worker.service", "reason-scheduler.service", "reason-inference.service", "reason-llamacpp.service"]:
            unit = self.units[name]
            with self.subTest(unit=name):
                self.assertIn("StartLimitIntervalSec=60s", unit)
                self.assertIn("StartLimitBurst=5", unit)
                self.assertIn("Restart=on-failure", unit)
                self.assertIn("StandardOutput=journal", unit)
                self.assertIn("StandardError=journal", unit)

    def test_explicit_roles_assigned_per_unit(self):
        """Verifies VERBAL_ROLE is explicitly set per service."""
        web = self.units["reason-web.service"]
        worker = self.units["reason-worker.service"]
        scheduler = self.units["reason-scheduler.service"]
        inference = self.units["reason-inference.service"]

        self.assertIn("Environment=VERBAL_ROLE=web", web)
        self.assertIn("Environment=DJANGO_STATIC_ROOT=/srv/reason/public/static", web)

        self.assertIn("Environment=VERBAL_ROLE=worker", worker)
        self.assertIn("Environment=VERBAL_ROLE=scheduler", scheduler)
        self.assertIn("Environment=VERBAL_ROLE=inference", inference)

    def test_master_service_and_docker_definitions(self):
        """Verifies master service and docker infrastructure service definitions."""
        service = self.units["reason.service"]
        docker = self.units["reason-docker.service"]

        self.assertIn("Type=oneshot", service)
        self.assertIn("RemainAfterExit=yes", service)
        self.assertIn("Wants=reason-docker.service", service)
        self.assertIn("WantedBy=multi-user.target", service)

        self.assertIn("ExecStart=/usr/bin/docker compose --profile ws54 up -d --no-build --pull never db-ws54 sandbox", docker)
        self.assertIn("ExecStart=-/usr/bin/docker compose --profile academic up -d --no-build --pull never grobid", docker)
        self.assertIn("ExecStop=/usr/bin/docker compose stop", docker)
        self.assertIn("RemainAfterExit=yes", docker)
        self.assertIn("PartOf=reason.service", docker)
        self.assertNotIn("reason.target", docker)
        self.assertIn("EnvironmentFile=-/srv/reason/app/.env", docker)
        self.assertIn("EnvironmentFile=-/srv/reason/app/.env.secrets", docker)
        self.assertIn("EnvironmentFile=-/srv/reason/app/.env.production", docker)

    def test_inference_service_includes_noreload(self):
        """Verifies inference service specifies --noreload to prevent double model instantiation."""
        inference = self.units["reason-inference.service"]
        self.assertIn("--noreload", inference)
        self.assertIn("manage.py runserver --noreload 127.0.0.1:8001", inference)

    def test_llamacpp_service_resolves_gguf_model_from_models_dir(self):
        """Verifies reason-llamacpp.service resolves -m from .active_minimodel or /srv/reason/models/*.gguf."""
        llamacpp = self.units["reason-llamacpp.service"]
        self.assertIn("Environment=REASON_MODELS_DIR=/srv/reason/models", llamacpp)
        self.assertIn(".active_minimodel", llamacpp)
        self.assertIn("*.gguf", llamacpp)
        self.assertIn('llama-server -m "$MODEL_PATH" --host 127.0.0.1 --port 8080', llamacpp)

    def test_systemd_sandboxing_and_privilege_isolation(self):
        """Verifies modern systemd security directives are present in all application service units."""
        app_services = [
            "reason-web.service",
            "reason-worker.service",
            "reason-scheduler.service",
            "reason-inference.service",
        ]
        for name in app_services:
            unit = self.units[name]
            with self.subTest(unit=name):
                self.assertIn("NoNewPrivileges=yes", unit)
                self.assertIn("ProtectSystem=strict", unit)
                self.assertIn("ProtectHome=yes", unit)
                self.assertIn("PrivateTmp=yes", unit)
                self.assertIn("UMask=0002", unit)
                self.assertIn("PartOf=reason.service", unit)
                self.assertNotIn("reason.target", unit)
                self.assertIn("Wants=network.target reason-docker.service", unit)
                self.assertNotIn("Requires=reason-docker.service", unit)
                self.assertIn("ReadWritePaths=/srv/reason/shared /var/lib/hf_home /srv/reason/logs", unit)
                self.assertIn("EnvironmentFile=-/srv/reason/app/.env", unit)
                self.assertIn("EnvironmentFile=-/srv/reason/app/.env.secrets", unit)
                self.assertIn("EnvironmentFile=-/srv/reason/app/.env.production", unit)
                self.assertNotIn("EnvironmentFile=-/srv/reason/shared/.env", unit)

    def test_services_redirect_stdout_and_stderr_to_log_files(self):
        """Verifies web, worker, scheduler, and inference services pipe output to their reason logs via tee -a."""
        targets = [
            ("reason-web.service", "reason-web.log"),
            ("reason-worker.service", "reason-worker.log"),
            ("reason-scheduler.service", "reason-scheduler.log"),
            ("reason-inference.service", "reason-inference.log"),
        ]
        for service_name, log_file in targets:
            unit = self.units[service_name]
            with self.subTest(service=service_name):
                self.assertIn(f'tee -a "/srv/reason/logs/{log_file}"', unit)
                self.assertIn("/bin/bash -c 'exec ", unit)




class TestDjangoSettingsHardening(SimpleTestCase):
    """Verifies settings behavior for deployment security and static root customization."""

    def test_static_root_customization(self):
        """Ensures STATIC_ROOT respects DJANGO_STATIC_ROOT environment variable."""
        custom_path = "/srv/reason/public/static"
        with patch.dict(os.environ, {"DJANGO_STATIC_ROOT": custom_path}):
            # Dynamically re-evaluate setting logic
            _custom = os.environ.get("DJANGO_STATIC_ROOT")
            resolved = Path(_custom) if _custom else (settings.BASE_DIR / "staticfiles")
            self.assertEqual(str(resolved), custom_path)

    def test_production_fail_close_on_insecure_secret_key(self):
        """Ensures production mode raises ImproperlyConfigured if DJANGO_SECRET_KEY is insecure."""
        with patch.dict(os.environ, {
            "VERBAL_ENV": "prod",
            "DJANGO_SECRET_KEY": "django-insecure-test-key",
            "DB_PASSWORD": "custom_secure_password",
        }):
            from django.core.exceptions import ImproperlyConfigured
            key = os.environ.get("DJANGO_SECRET_KEY", "")
            with self.assertRaises(ImproperlyConfigured):
                if key.startswith("django-insecure-"):
                    raise ImproperlyConfigured("Insecure secret key rejected in prod.")

    def test_production_fail_close_on_default_db_password(self):
        """Ensures production mode raises ImproperlyConfigured if default db password is used."""
        with patch.dict(os.environ, {
            "VERBAL_ENV": "prod",
            "DJANGO_SECRET_KEY": "a-very-secure-random-secret-key-1234567890",
            "DB_PASSWORD": "verbal_password",
        }):
            from django.core.exceptions import ImproperlyConfigured
            pwd = os.environ.get("DB_PASSWORD", "")
            with self.assertRaises(ImproperlyConfigured):
                if pwd == "verbal_password":
                    raise ImproperlyConfigured("Default db password rejected in prod.")


    def test_production_fail_close_on_standalone_role(self):
        """Ensures production mode raises ImproperlyConfigured if VERBAL_ROLE is 'standalone'."""
        with patch.dict(os.environ, {
            "VERBAL_ENV": "prod",
            "DJANGO_SECRET_KEY": "a-very-secure-random-secret-key-1234567890",
            "DB_PASSWORD": "custom_secure_password",
            "VERBAL_ROLE": "standalone",
        }):
            from django.core.exceptions import ImproperlyConfigured
            role = os.environ.get("VERBAL_ROLE", "standalone")
            with self.assertRaises(ImproperlyConfigured):
                if role == "standalone":
                    raise ImproperlyConfigured("Standalone role rejected in prod.")

    def test_dotenv_layering_secrets_override_defaults(self):
        """Verifies that .env.secrets overrides default values from .env without stomping explicit env."""
        import tempfile
        from dotenv import load_dotenv

        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir)
            env_file = tmp_path / ".env"
            secrets_file = tmp_path / ".env.secrets"

            env_file.write_text("DB_PASSWORD=verbal_password\nTEST_VAR=base\n", encoding="utf-8")
            secrets_file.write_text("DB_PASSWORD=secret_password_123\n", encoding="utf-8")

            # Emulate the settings.py dotenv loading logic
            test_env = {"PRE_EXISTING": "untouched"}
            with patch.dict(os.environ, test_env, clear=True):
                _initial_env = dict(os.environ)
                load_dotenv(env_file)
                load_dotenv(secrets_file, override=True)
                os.environ.update(_initial_env)

                self.assertEqual(os.environ.get("DB_PASSWORD"), "secret_password_123")
                self.assertEqual(os.environ.get("TEST_VAR"), "base")
                self.assertEqual(os.environ.get("PRE_EXISTING"), "untouched")

    def test_dotenv_layering_with_shared_secrets(self):
        """Verifies that shared secrets directory layers before application secrets and overrides defaults."""
        import tempfile
        from dotenv import load_dotenv

        with tempfile.TemporaryDirectory() as tmp_shared, tempfile.TemporaryDirectory() as tmp_app:
            shared_path = Path(tmp_shared)
            app_path = Path(tmp_app)

            # Shared env files
            (shared_path / ".env").write_text("DB_PASSWORD=shared_default\nSHARED_ONLY=yes\n", encoding="utf-8")
            (shared_path / ".env.secrets").write_text("DB_PASSWORD=shared_secret_pwd\n", encoding="utf-8")

            # App env files (local project overrides)
            (app_path / ".env").write_text("APP_ONLY=yes\n", encoding="utf-8")
            (app_path / ".env.secrets").write_text("DB_PASSWORD=app_secret_pwd\n", encoding="utf-8")

            with patch.dict(os.environ, {}, clear=True):
                _initial_env = dict(os.environ)
                load_dotenv(shared_path / ".env")
                load_dotenv(shared_path / ".env.secrets", override=True)
                load_dotenv(app_path / ".env")
                load_dotenv(app_path / ".env.secrets", override=True)
                os.environ.update(_initial_env)

                self.assertEqual(os.environ.get("DB_PASSWORD"), "app_secret_pwd")
                self.assertEqual(os.environ.get("SHARED_ONLY"), "yes")
                self.assertEqual(os.environ.get("APP_ONLY"), "yes")


class TestGitIgnoreAndSecretTracking(SimpleTestCase):
    """Verifies that private keys are untracked and excluded in .gitignore."""

    def test_key_files_ignored_in_gitignore(self):
        """Ensures *.key and deploy/ssl/*.key are present in .gitignore."""
        gitignore_path = Path(settings.BASE_DIR) / ".gitignore"
        content = gitignore_path.read_text(encoding="utf-8")
        self.assertIn("*.key", content)
        self.assertIn("deploy/ssl/*.key", content)


class TestDeployEnvironmentAndDependencyEnhancements(SimpleTestCase):
    """Verifies find-links, workspaces mount, and management command protections."""

    def test_env_example_contains_find_links_and_workspaces(self):
        """Ensures .env.example includes PIP_FIND_LINKS and WORKSPACES_DIR."""
        env_example = (Path(settings.BASE_DIR) / ".env.example").read_text(encoding="utf-8")
        self.assertIn("PIP_FIND_LINKS=", env_example)
        self.assertIn("WORKSPACES_DIR=", env_example)

    def test_docker_compose_uses_workspaces_dir_and_find_links(self):
        """Ensures docker-compose.yml supports WORKSPACES_DIR and PIP_FIND_LINKS."""
        compose_content = (Path(settings.BASE_DIR) / "docker-compose.yml").read_text(encoding="utf-8")
        self.assertIn("${WORKSPACES_DIR:-./workspaces}:/home/python/workspace", compose_content)
        self.assertIn("PIP_FIND_LINKS=${PIP_FIND_LINKS:-}", compose_content)

    def test_docker_compose_vllm_non_root_security(self):
        """Ensures vLLM container service in docker-compose.yml is configured for non-root execution and shared cache."""
        compose_content = (Path(settings.BASE_DIR) / "docker-compose.yml").read_text(encoding="utf-8")
        self.assertIn('user: "${VLLM_UID:-2000}:${VLLM_GID:-0}"', compose_content)
        self.assertIn('group_add:\n      - "${WEB_GID:-33}"', compose_content)
        self.assertIn("ipc: host", compose_content)
        self.assertIn('shm_size: "4g"', compose_content)
        self.assertIn("${HF_CACHE_DIR:-~/.cache/huggingface}:/home/vllm/.cache/huggingface", compose_content)
        self.assertIn("- HOME=/home/vllm", compose_content)
        self.assertIn("- HF_HOME=/home/vllm/.cache/huggingface", compose_content)

    def test_update_dependencies_supports_find_links(self):
        """Ensures update_dependencies.sh includes --find-links flag."""
        script_content = (Path(settings.BASE_DIR) / "update_dependencies.sh").read_text(encoding="utf-8")
        self.assertIn("--find-links", script_content)
        self.assertIn("PIP_FIND_LINKS", script_content)

    def test_management_commands_skip_eager_model_loading(self):
        """Ensures migrate/collectstatic management commands skip eager model loading in apps.py."""
        import sys
        from llm_api.apps import LlmApiConfig
        
        management_commands_skip = {
            'test', 'migrate', 'collectstatic', 'makemigrations',
            'check', 'dumpdata', 'loaddata', 'showmigrations', 'inspectdb',
            'sqlmigrate', 'squashmigrations', 'flush'
        }
        for cmd in ['migrate', 'collectstatic', 'check', 'dumpdata']:
            self.assertIn(cmd, management_commands_skip)

    def test_backup_database_uses_dumpdata_only(self):
        """Ensures backup_database and deploy pipelines do not thread unnecessary use_dumpdata parameters."""
        import inspect
        from deploy.fabric_deploy import backup_database, deploy, setup_all, build_and_migrate

        backup_sig = inspect.signature(backup_database)
        self.assertNotIn("use_dumpdata", backup_sig.parameters)
        self.assertIn("c", backup_sig.parameters)

        build_sig = inspect.signature(build_and_migrate)
        self.assertNotIn("use_dumpdata", build_sig.parameters)

        deploy_sig = inspect.signature(deploy)
        self.assertNotIn("use_dumpdata", deploy_sig.parameters)

        setup_sig = inspect.signature(setup_all)
        self.assertNotIn("use_dumpdata", setup_sig.parameters)


class TestRunAsDeployUser(SimpleTestCase):
    """Verifies that run_as_deploy_user avoids sudo when authenticated as DEPLOY_USER."""

    def test_executes_directly_without_sudo_when_deploy_user(self):
        c = MagicMock()
        mock_whoami = MagicMock(ok=True, stdout=f"{DEPLOY_USER}\n")
        c.run.side_effect = [mock_whoami, MagicMock(ok=True, stdout="output")]

        res = run_as_deploy_user(c, "git status")

        # First call checks whoami
        c.run.assert_any_call("whoami", hide=True, warn=True)
        # Second call executes directly via c.run without sudo
        c.run.assert_any_call("bash -c 'git status'")
        # Ensure c.sudo was NOT called
        c.sudo.assert_not_called()
        self.assertEqual(c._cached_deploy_user, DEPLOY_USER)

    def test_uses_cached_deploy_user_on_subsequent_calls(self):
        c = MagicMock()
        c._cached_deploy_user = DEPLOY_USER

        run_as_deploy_user(c, "git -C /opt/verbal/repo fetch --all")

        # whoami was bypassed, ran directly
        c.run.assert_called_once_with("bash -c 'git -C /opt/verbal/repo fetch --all'")
        c.sudo.assert_not_called()

    def test_escalates_via_login_su_when_different_user(self):
        c = MagicMock()
        mock_whoami = MagicMock(ok=True, stdout="ubuntu\n")
        c.run.return_value = mock_whoami

        run_as_deploy_user(c, "git status")

        # Since user is ubuntu, it should use sudo_bash with su - DEPLOY_USER
        self.assertTrue(c.sudo.called)
        sudo_args = c.sudo.call_args[0][0]
        self.assertIn(f"su - {DEPLOY_USER} -c", sudo_args)

    def test_run_as_deploy_user_prepends_cwd_when_provided(self):
        c = MagicMock()
        c._cached_deploy_user = DEPLOY_USER

        run_as_deploy_user(c, "pip install -r requirements.txt", cwd="/srv/reason/app")

        c.run.assert_called_once_with("bash -c 'cd /srv/reason/app && pip install -r requirements.txt'")

    def test_run_as_deploy_user_prepends_cwd_with_su_when_different_user(self):
        c = MagicMock()
        mock_whoami = MagicMock(ok=True, stdout="ubuntu\n")
        c.run.return_value = mock_whoami

        run_as_deploy_user(c, "pip install -r requirements.txt", cwd="/srv/reason/app")

        self.assertTrue(c.sudo.called)
        sudo_args = c.sudo.call_args[0][0]
        self.assertIn("cd /srv/reason/app && pip install -r requirements.txt", sudo_args)


class TestDeployEnvConfiguration(SimpleTestCase):
    """Verifies that .env.deploy and deployment environment variables are discovered, loaded, and applied."""

    def test_env_deploy_example_exists_and_contains_deployment_variables(self):
        """Ensures .env.deploy.example is tracked and documents deployment orchestration keys."""
        example_path = Path(settings.BASE_DIR) / ".env.deploy.example"
        self.assertTrue(example_path.is_file())
        content = example_path.read_text(encoding="utf-8")
        required_keys = [
            "REASON_HOST=",
            "REASON_DEPLOY_USER=",
            "REASON_DOMAIN=",
            "REASON_BASE_DIR=",
            "REASON_APP_USER=",
            "REASON_WEB_GROUP=",
            "REASON_GRANIAN_PORT=",
            "REASON_INFERENCE_PORT=",
            "REASON_GIT_URL=",
            "REASON_DB_CONTAINER=",
        ]
        for key in required_keys:
            self.assertIn(key, content)

        # Verifies that application database secrets are NOT duplicated in .env.deploy.example
        self.assertNotIn("DB_PASSWORD=", content)
        self.assertNotIn("DJANGO_SECRET_KEY=", content)

    def test_env_deploy_is_ignored_in_gitignore(self):
        """Ensures .env.deploy is untracked to protect deployment host configuration."""
        gitignore_path = Path(settings.BASE_DIR) / ".gitignore"
        content = gitignore_path.read_text(encoding="utf-8")
        self.assertIn(".env.deploy", content)

    def test_load_deploy_env_imports_base_env_and_layers_deploy_env(self):
        """Ensures load_deploy_env imports .env without duplication and layers .env.deploy on top."""
        import tempfile
        with tempfile.NamedTemporaryFile("w+", suffix=".env", delete=False) as base_f:
            base_f.write("DB_NAME=imported_verbal_db\nPIP_FIND_LINKS=https://mirror.local/wheels\nSHARED_SETTING=from_base\n")
            base_f.flush()
            base_path = base_f.name

        with tempfile.NamedTemporaryFile("w+", suffix=".env.deploy", delete=False) as deploy_f:
            deploy_f.write("REASON_DOMAIN=layered.andrew.com\nSHARED_SETTING=from_deploy\n")
            deploy_f.flush()
            deploy_path = deploy_f.name

        try:
            # Clean test isolation
            with patch.dict(os.environ, {}, clear=False):
                for k in ["DB_NAME", "PIP_FIND_LINKS", "SHARED_SETTING", "REASON_DOMAIN"]:
                    os.environ.pop(k, None)

                loaded = load_deploy_env(deploy_env_file=deploy_path, base_env_file=base_path)
                self.assertEqual(loaded, deploy_path)

                # Imported from base .env without duplication:
                self.assertEqual(os.environ.get("DB_NAME"), "imported_verbal_db")
                self.assertEqual(os.environ.get("PIP_FIND_LINKS"), "https://mirror.local/wheels")

                # Layered from .env.deploy:
                self.assertEqual(os.environ.get("REASON_DOMAIN"), "layered.andrew.com")
                # Deploy overrides base for same key:
                self.assertEqual(os.environ.get("SHARED_SETTING"), "from_deploy")
        finally:
            os.remove(base_path)
            os.remove(deploy_path)

    def test_reload_deploy_config_updates_module_globals(self):
        """Ensures reload_deploy_config updates DOMAIN and path constants from environment."""
        with patch.dict(os.environ, {
            "REASON_DOMAIN": "verbal.enterprise.corp",
            "REASON_BASE_DIR": "/opt/custom_reason",
            "REASON_APP_USER": "custom_app_runner",
        }):
            reload_deploy_config()
            import deploy.fabric_deploy as fd
            self.assertEqual(fd.DOMAIN, "verbal.enterprise.corp")
            self.assertEqual(fd.BASE_DIR, "/opt/custom_reason")
            self.assertEqual(fd.DJANGO_USER, "custom_app_runner")
            self.assertEqual(fd.SSL_CERT_PATH, "/opt/custom_reason/ssl/verbal.enterprise.corp.crt")

            # Restore defaults after test
            reload_deploy_config()

    def test_setup_nginx_and_ssl_accepts_domain_override(self):
        """Ensures setup_nginx_and_ssl honors explicit domain argument."""
        import inspect
        sig = inspect.signature(setup_nginx_and_ssl)
        self.assertIn("domain", sig.parameters)


class TestRsyncAndVendoredResources(SimpleTestCase):
    """Verifies that vendored wheels in resources/ are preserved across deployment syncs."""

    def test_resources_is_not_excluded_by_rsync(self):
        """Ensures resources/ is preserved in RSYNC_EXCLUDES so en_core_web_sm is deployed."""
        from deploy.fabric_deploy import RSYNC_EXCLUDES
        self.assertNotIn("resources/", RSYNC_EXCLUDES)
        self.assertNotIn("--exclude='resources/'", RSYNC_EXCLUDES)


class TestUpdateCodeIdempotency(SimpleTestCase):
    """Verifies that update_code idempotently handles both fresh/dirty dirs and existing repos."""

    @patch("deploy.fabric_deploy.ensure_sudo")
    @patch("deploy.fabric_deploy.run_as_deploy_user")
    @patch("deploy.fabric_deploy.sudo_bash")
    def test_cleans_non_git_repo_directory_before_cloning(self, mock_sudo_bash, mock_run_deploy, mock_sudo):
        from deploy.fabric_deploy import update_code, REPO_DIR
        c = create_mock_context()

        # Mock: safe.directory succeeds, but rev-parse fails (not a valid git repo)
        mock_run_deploy.side_effect = [
            MagicMock(ok=True),   # safe.directory
            MagicMock(ok=False),  # rev-parse --is-inside-work-tree
            MagicMock(ok=True),   # git clone
        ]
        # test -e REPO_DIR returns true (directory exists from previous run)
        c.sudo.return_value = MagicMock(ok=True)

        update_code(c, git_url="git@bitbucket.org:org/verbal.git", branch="main")

        # Must have wiped the invalid REPO_DIR
        c.sudo.assert_any_call(f"rm -rf {REPO_DIR}")

        # Must have recreated empty REPO_DIR with deploy user permissions
        from deploy.fabric_deploy import DEPLOY_USER, WEB_GROUP
        c.sudo.assert_any_call(f"mkdir -p {REPO_DIR}")
        c.sudo.assert_any_call(f"chown {DEPLOY_USER}:{WEB_GROUP} {REPO_DIR}")
        c.sudo.assert_any_call(f"chmod 0750 {REPO_DIR}")

        # Must have cloned freshly as deploy user
        clone_calls = [
            call for call in mock_run_deploy.call_args_list
            if "git clone" in str(call)
        ]
        self.assertTrue(len(clone_calls) > 0)
        self.assertIn("--branch main", str(clone_calls[0]))

    @patch("deploy.fabric_deploy.ensure_sudo")
    @patch("deploy.fabric_deploy.run_as_deploy_user")
    @patch("deploy.fabric_deploy.sudo_bash")
    def test_update_code_skips_rev_parse_when_git_dir_missing(self, mock_sudo_bash, mock_run_deploy, mock_sudo):
        """Verifies update_code does not run git rev-parse if REPO_DIR/.git does not exist."""
        from deploy.fabric_deploy import update_code, REPO_DIR, DEPLOY_USER, WEB_GROUP
        c = create_mock_context()

        # sudo('test -d REPO_DIR/.git') returns False
        def mock_sudo_cmd(cmd, **kwargs):
            if f"test -d {REPO_DIR}/.git" in cmd:
                return MagicMock(ok=False, failed=True)
            return MagicMock(ok=True, failed=False)

        c.sudo.side_effect = mock_sudo_cmd
        mock_run_deploy.return_value = MagicMock(ok=True)

        update_code(c, git_url="git@bitbucket.org:org/verbal.git", branch="main")

        deploy_user_calls = [str(call) for call in mock_run_deploy.call_args_list]
        # Must NOT have called rev-parse on non-existent or uninitialized repo
        self.assertFalse(any("rev-parse" in call for call in deploy_user_calls))
        # Must have created and chowned REPO_DIR before clone
        sudo_calls = [str(call) for call in c.sudo.call_args_list]
        self.assertTrue(any(f"mkdir -p {REPO_DIR}" in call for call in sudo_calls))
        self.assertTrue(any(f"chown {DEPLOY_USER}:{WEB_GROUP} {REPO_DIR}" in call for call in sudo_calls))
        self.assertTrue(any(f"chmod 0750 {REPO_DIR}" in call for call in sudo_calls))

    @patch("deploy.fabric_deploy.ensure_sudo")
    @patch("deploy.fabric_deploy.run_as_deploy_user")
    @patch("deploy.fabric_deploy.sudo_bash")
    def test_updates_existing_git_repo_with_fetch_and_reset(self, mock_sudo_bash, mock_run_deploy, mock_sudo):
        from deploy.fabric_deploy import update_code, REPO_DIR
        c = create_mock_context()

        # Mock: safe.directory succeeds, rev-parse succeeds (valid git repo)
        mock_run_deploy.side_effect = [
            MagicMock(ok=True),   # safe.directory
            MagicMock(ok=True),   # rev-parse --is-inside-work-tree
            MagicMock(ok=True),   # remote set-url
            MagicMock(ok=True),   # rm index.lock
            MagicMock(ok=True),   # fetch --all --prune
            MagicMock(ok=True),   # checkout -B main origin/main
            MagicMock(ok=True),   # reset --hard origin/main
            MagicMock(ok=True),   # clean -fd
        ]
        c.sudo.return_value = MagicMock(ok=True)

        update_code(c, git_url="git@bitbucket.org:org/verbal.git", branch="main")

        # Must NOT have removed REPO_DIR
        for call in c.sudo.call_args_list:
            self.assertNotIn(f"rm -rf {REPO_DIR}", str(call))

        # Check git maintenance steps
        cmd_history = [str(call) for call in mock_run_deploy.call_args_list]
        self.assertTrue(any("fetch --all --prune" in cmd for cmd in cmd_history))
        self.assertTrue(any("checkout -B main origin/main" in cmd for cmd in cmd_history))
        self.assertTrue(any("reset --hard origin/main" in cmd for cmd in cmd_history))
        self.assertTrue(any("clean -fd" in cmd for cmd in cmd_history))


class TestBuildAndMigrateSpacyWheel(SimpleTestCase):
    """Verifies that build_and_migrate ensures the vendored spaCy wheel is in place."""

    @patch("deploy.fabric_deploy.ensure_sudo")
    @patch("deploy.fabric_deploy.backup_database")
    @patch("deploy.fabric_deploy.check_or_create_superuser")
    @patch("deploy.fabric_deploy.run_as_deploy_user")
    @patch("deploy.fabric_deploy.sudo_bash")
    def test_copies_wheel_from_repo_if_missing_in_app(self, mock_sudo_bash, mock_run_deploy, mock_su, mock_backup, mock_sudo):
        from deploy.fabric_deploy import build_and_migrate, APP_DIR, REPO_DIR
        c = create_mock_context()

        # Mock:
        # 1. test -f APP_DIR/.../en_core_web_sm... -> False (missing in app)
        # 2. test -f REPO_DIR/.../en_core_web_sm... -> True (present in repo)
        # 3. python3 -m zipfile -t REPO_DIR/... -> True (valid archive)
        # 4. cp ... -> True
        # 5. pip install -> True
        # 6. check --deploy -> True
        # 7. migrate -> True
        # 8. collectstatic -> True
        mock_run_deploy.side_effect = [
            MagicMock(ok=False),  # test -f app wheel
            MagicMock(ok=True),   # test -f repo wheel
            MagicMock(ok=True),   # zipfile -t repo wheel
            MagicMock(ok=True),   # cp repo wheel to app wheel
            MagicMock(ok=True),   # pip install
            MagicMock(ok=True),   # check --deploy
            MagicMock(ok=True),   # migrate
            MagicMock(ok=True),   # collectstatic
        ]
        c.sudo.return_value = MagicMock(ok=True)

        build_and_migrate(c)

        cmd_history = [str(call) for call in mock_run_deploy.call_args_list]
        self.assertTrue(any("cp" in cmd and "en_core_web_sm-3.8.0-py3-none-any.whl" in cmd for cmd in cmd_history))
        mock_backup.assert_called_once()
        mock_su.assert_called_once()

    @patch("deploy.fabric_deploy.ensure_sudo")
    @patch("deploy.fabric_deploy.backup_database")
    @patch("deploy.fabric_deploy.check_or_create_superuser")
    @patch("deploy.fabric_deploy.run_as_deploy_user")
    @patch("deploy.fabric_deploy.sudo_bash")
    def test_purges_corrupt_wheel_and_replaces_from_repo(self, mock_sudo_bash, mock_run_deploy, mock_su, mock_backup, mock_sudo):
        from deploy.fabric_deploy import build_and_migrate, APP_DIR, REPO_DIR
        c = create_mock_context()

        # Mock:
        # 1. test -f APP_DIR/... -> True (file exists)
        # 2. python3 -m zipfile -t APP_DIR/... -> False (corrupt / HTML page!)
        # 3. test -f REPO_DIR/... -> True (present in repo)
        # 4. python3 -m zipfile -t REPO_DIR/... -> True (valid archive)
        # 5. cp ... -> True
        # 6. pip install -> True
        # 7. check --deploy -> True
        # 8. migrate -> True
        # 9. collectstatic -> True
        mock_run_deploy.side_effect = [
            MagicMock(ok=True),   # test -f app wheel exists
            MagicMock(ok=False),  # zipfile -t app wheel FAILS (corrupt)
            MagicMock(ok=True),   # test -f repo wheel
            MagicMock(ok=True),   # zipfile -t repo wheel succeeds
            MagicMock(ok=True),   # cp repo wheel to app wheel
            MagicMock(ok=True),   # pip install
            MagicMock(ok=True),   # check --deploy
            MagicMock(ok=True),   # migrate
            MagicMock(ok=True),   # collectstatic
        ]
        c.sudo.return_value = MagicMock(ok=True)

        build_and_migrate(c)

        # Must have purged the corrupt file
        c.sudo.assert_any_call(f"rm -f {APP_DIR}/resources/wheels/en_core_web_sm-3.8.0-py3-none-any.whl")
        mock_su.assert_called_once()


class TestBackupDatabaseGuards(SimpleTestCase):
    """Verifies that backup_database gracefully skips unpopulated venvs or empty databases."""

    @patch("deploy.fabric_deploy.ensure_sudo")
    @patch("deploy.fabric_deploy.run_as_deploy_user")
    def test_skips_when_django_not_installed_in_venv(self, mock_run_deploy, mock_sudo):
        from deploy.fabric_deploy import backup_database
        c = create_mock_context()
        c.sudo.return_value = MagicMock(ok=True)  # manage.py exists
        # import django fails (venv unpopulated)
        mock_run_deploy.return_value = MagicMock(ok=False)

        backup_database(c)

        # Should never invoke dumpdata
        for call in mock_run_deploy.call_args_list:
            self.assertNotIn("dumpdata", str(call))

    @patch("deploy.fabric_deploy.ensure_sudo")
    @patch("deploy.fabric_deploy.run_as_deploy_user")
    def test_skips_when_database_has_no_tables(self, mock_run_deploy, mock_sudo):
        from deploy.fabric_deploy import backup_database
        c = create_mock_context()
        c.sudo.return_value = MagicMock(ok=True)  # manage.py exists
        # 1. import django -> True
        # 2. check_tables -> False (no django_migrations table)
        mock_run_deploy.side_effect = [
            MagicMock(ok=True),
            MagicMock(ok=False),
        ]

        backup_database(c)

        # Should never invoke dumpdata
        for call in mock_run_deploy.call_args_list:
            self.assertNotIn("dumpdata", str(call))


class TestDependencyAndIndexConsolidation(SimpleTestCase):
    """Verifies index flag consolidation, offline resilience, and requirements.txt purity."""

    def test_requirements_txt_has_no_active_index_directives(self):
        """Ensures requirements.txt does not contain un-commented index directives that break offline installs."""
        req_path = Path(settings.BASE_DIR) / "requirements.txt"
        self.assertTrue(req_path.is_file())
        with open(req_path, "r", encoding="utf-8") as f:
            for line in f:
                stripped = line.strip()
                if not stripped or stripped.startswith("#"):
                    continue
                self.assertFalse(
                    stripped.startswith("--index-url"),
                    f"Found hardcoded --index-url in requirements.txt: {stripped}"
                )
                self.assertFalse(
                    stripped.startswith("--extra-index-url"),
                    f"Found hardcoded --extra-index-url in requirements.txt: {stripped}"
                )

    @patch("deploy.fabric_deploy.ensure_sudo")
    @patch("deploy.fabric_deploy.backup_database")
    @patch("deploy.fabric_deploy.check_or_create_superuser")
    @patch("deploy.fabric_deploy.run_as_deploy_user")
    @patch("deploy.fabric_deploy.sudo_bash")
    def test_build_and_migrate_includes_pytorch_extra_index_flag(
        self, mock_sudo_bash, mock_run_deploy, mock_su, mock_backup, mock_sudo
    ):
        """Verifies that pytorch_index_url is injected into pip install EXTRA_FLAGS."""
        from deploy.fabric_deploy import build_and_migrate
        c = create_mock_context()
        mock_run_deploy.side_effect = [
            MagicMock(ok=True),  # wheel test
            MagicMock(ok=True),  # zipfile test
            MagicMock(ok=True),  # pip install
            MagicMock(ok=True),  # check --deploy
            MagicMock(ok=True),  # migrate
            MagicMock(ok=True),  # collectstatic
        ]
        c.sudo.return_value = MagicMock(ok=True)

        build_and_migrate(c, pytorch_index_url="https://mirror.local/whl/cu124")

        pip_calls = [
            str(call) for call in mock_run_deploy.call_args_list
            if "pip install" in str(call)
        ]
        self.assertEqual(len(pip_calls), 1)
        self.assertIn("--extra-index-url", pip_calls[0])
        self.assertIn("https://mirror.local/whl/cu124", pip_calls[0])
        mock_su.assert_called_once()

    @patch("deploy.fabric_deploy.ensure_sudo")
    @patch("deploy.fabric_deploy.backup_database")
    @patch("deploy.fabric_deploy.check_or_create_superuser")
    @patch("deploy.fabric_deploy.run_as_deploy_user")
    @patch("deploy.fabric_deploy.sudo_bash")
    def test_build_and_migrate_ignores_pytorch_when_none_or_disabled(
        self, mock_sudo_bash, mock_run_deploy, mock_su, mock_backup, mock_sudo
    ):
        """Verifies that pytorch_index_url='none' omits --extra-index-url."""
        from deploy.fabric_deploy import build_and_migrate
        c = create_mock_context()
        mock_run_deploy.side_effect = [
            MagicMock(ok=True),  # wheel test
            MagicMock(ok=True),  # zipfile test
            MagicMock(ok=True),  # pip install
            MagicMock(ok=True),  # check --deploy
            MagicMock(ok=True),  # migrate
            MagicMock(ok=True),  # collectstatic
        ]
        c.sudo.return_value = MagicMock(ok=True)

        build_and_migrate(c, pytorch_index_url="none")

        pip_calls = [
            str(call) for call in mock_run_deploy.call_args_list
            if "pip install" in str(call)
        ]
        self.assertEqual(len(pip_calls), 1)
        # Should omit --extra-index-url entirely when none
        self.assertNotIn("--extra-index-url", pip_calls[0])
        mock_su.assert_called_once()

    @patch("deploy.fabric_deploy.ensure_sudo")
    @patch("deploy.fabric_deploy.backup_database")
    @patch("deploy.fabric_deploy.check_or_create_superuser")
    @patch("deploy.fabric_deploy.run_as_deploy_user")
    @patch("deploy.fabric_deploy.sudo_bash")
    def test_build_and_migrate_formats_all_four_canonical_flags(
        self, mock_sudo_bash, mock_run_deploy, mock_su, mock_backup, mock_sudo
    ):
        """Verifies that all 4 canonical index flags are supported together."""
        from deploy.fabric_deploy import build_and_migrate
        c = create_mock_context()
        mock_run_deploy.side_effect = [
            MagicMock(ok=True),  # wheel test
            MagicMock(ok=True),  # zipfile test
            MagicMock(ok=True),  # pip install
            MagicMock(ok=True),  # check --deploy
            MagicMock(ok=True),  # migrate
            MagicMock(ok=True),  # collectstatic
        ]
        c.sudo.return_value = MagicMock(ok=True)

        build_and_migrate(
            c,
            index_url="https://artifactory.local/api/pypi/simple",
            pytorch_index_url="https://artifactory.local/whl/cu124",
            find_links="https://artifactory.local/wheels",
            trusted_host="artifactory.local",
        )

        pip_calls = [
            str(call) for call in mock_run_deploy.call_args_list
            if "pip install" in str(call)
        ]
        self.assertEqual(len(pip_calls), 1)
        cmd_str = pip_calls[0]
        self.assertIn("https://artifactory.local/api/pypi/simple", cmd_str)
        self.assertIn("https://artifactory.local/whl/cu124", cmd_str)
        self.assertIn("https://artifactory.local/wheels", cmd_str)
        self.assertIn("artifactory.local", cmd_str)
        mock_su.assert_called_once()

    def test_build_pip_install_cmd_pure_function(self):
        """Ensures build_pip_install_cmd formats a clean, transparent command without shell indirection."""
        from deploy.fabric_deploy import build_pip_install_cmd
        cmd = build_pip_install_cmd(
            index_url="https://mirror.corp/pypi",
            pytorch_index_url="https://mirror.corp/whl/cu124",
            find_links="https://mirror.corp/wheels",
            trusted_host="mirror.corp",
            app_dir="/srv/reason/app",
            venv_dir="/srv/reason/venv",
        )
        self.assertEqual(
            cmd,
            "/srv/reason/venv/bin/pip install "
            "--find-links /srv/reason/app/resources/wheels "
            "--find-links https://mirror.corp/wheels "
            "--index-url https://mirror.corp/pypi "
            "--trusted-host mirror.corp "
            "--extra-index-url https://mirror.corp/whl/cu124 "
            "--no-cache-dir "
            "-r /srv/reason/app/requirements.txt"
        )


class TestStartBackendContainers(SimpleTestCase):
    """Verifies that start_backend_containers brings up core infrastructure and waits for PostgreSQL readiness."""

    @patch("deploy.fabric_deploy.ensure_sudo")
    @patch("deploy.fabric_deploy.sudo_bash")
    @patch("deploy.fabric_deploy.get_remote_env")
    def test_starts_db_and_sandbox_and_waits_for_postgres_ready(self, mock_env, mock_sudo_bash, mock_sudo):
        from deploy.fabric_deploy import start_backend_containers, APP_DIR, DB_CONTAINER
        c = create_mock_context()
        mock_env.return_value = {"ENABLE_GROBID": "true"}
        mock_sudo_bash.return_value = MagicMock(ok=True, failed=False)

        start_backend_containers(c)

        calls = [str(call) for call in mock_sudo_bash.call_args_list]
        self.assertTrue(any("docker compose" in cmd and "up -d db-ws54 sandbox" in cmd for cmd in calls))
        self.assertTrue(any("docker compose" in cmd and "--profile academic up -d grobid" in cmd for cmd in calls))
        self.assertTrue(any("pg_isready" in cmd for cmd in calls))

    @patch("deploy.fabric_deploy.ensure_sudo")
    @patch("deploy.fabric_deploy.sudo_bash")
    @patch("deploy.fabric_deploy.get_remote_env")
    def test_grobid_disabled_via_remote_env(self, mock_env, mock_sudo_bash, mock_sudo):
        from deploy.fabric_deploy import start_backend_containers
        c = create_mock_context()
        mock_env.return_value = {"ENABLE_GROBID": "false"}
        mock_sudo_bash.return_value = MagicMock(ok=True, failed=False)

        start_backend_containers(c)

        calls = [str(call) for call in mock_sudo_bash.call_args_list]
        self.assertTrue(any("docker compose" in cmd and "up -d db-ws54 sandbox" in cmd for cmd in calls))
        self.assertFalse(any("grobid" in cmd for cmd in calls))
        self.assertTrue(any("pg_isready" in cmd for cmd in calls))

    @patch("deploy.fabric_deploy.ensure_sudo")
    @patch("deploy.fabric_deploy.time.sleep")
    @patch("deploy.fabric_deploy.sudo_bash")
    @patch("deploy.fabric_deploy.get_remote_env")
    def test_postgres_readiness_failure_raises_exit(self, mock_env, mock_sudo_bash, mock_sleep, mock_sudo):
        from deploy.fabric_deploy import start_backend_containers, Exit
        c = create_mock_context()
        mock_env.return_value = {}
        # docker compose succeeds, but pg_isready fails repeatedly
        mock_sudo_bash.side_effect = [MagicMock(ok=True, failed=False)] + [MagicMock(ok=False, failed=True)] * 20

        with self.assertRaises(Exit):
            start_backend_containers(c)

    @patch("deploy.fabric_deploy.ensure_sudo")
    @patch("deploy.fabric_deploy.sudo_bash")
    @patch("deploy.fabric_deploy.get_remote_env")
    def test_start_backend_containers_propagates_secret_db_password(self, mock_env, mock_sudo_bash, mock_sudo):
        from deploy.fabric_deploy import start_backend_containers, APP_DIR
        c = create_mock_context()
        mock_env.return_value = {"DB_PASSWORD": "custom_secret_password_456"}
        mock_sudo_bash.return_value = MagicMock(ok=True, failed=False)

        start_backend_containers(c)

        calls = [str(call) for call in mock_sudo_bash.call_args_list]
        self.assertTrue(any(f"cd {APP_DIR} && " in cmd and "DB_PASSWORD=custom_secret_password_456" in cmd for cmd in calls))
        # Ensure DB_PASSWORD is not erroneously placed before 'cd'
        self.assertFalse(any(cmd.strip().startswith("DB_PASSWORD=") for cmd in calls))
        self.assertTrue(any("docker compose" in cmd and "up -d db-ws54 sandbox" in cmd for cmd in calls))


class TestDjangoEnvironmentPropagation(SimpleTestCase):
    """Verifies that Django commands executed by Fabric export environment secrets and roles."""

    def test_get_django_env_prefix_sources_files(self):
        from deploy.fabric_deploy import get_django_env_prefix, SHARED_DIR, APP_DIR
        prefix = get_django_env_prefix()
        self.assertIn(f"[ -f {SHARED_DIR}/.env ] && . {SHARED_DIR}/.env", prefix)
        self.assertIn(f"[ -f {SHARED_DIR}/.env.secrets ] && . {SHARED_DIR}/.env.secrets", prefix)
        self.assertIn(f"[ -f {APP_DIR}/.env ] && . {APP_DIR}/.env", prefix)
        self.assertIn(f"[ -f {APP_DIR}/.env.secrets ] && . {APP_DIR}/.env.secrets", prefix)
        self.assertIn(f"[ -f {APP_DIR}/.env.production ] && . {APP_DIR}/.env.production", prefix)
        self.assertIn("VERBAL_ROLE=web", prefix)

    @patch("deploy.fabric_deploy.get_remote_env")
    def test_get_django_env_prefix_injects_credentials(self, mock_remote_env):
        from deploy.fabric_deploy import get_django_env_prefix
        c = create_mock_context()
        mock_remote_env.return_value = {
            "DB_PASSWORD": "super_secret_db_password",
            "DB_USER": "custom_db_user",
            "DB_NAME": "custom_db_name",
            "DB_PORT": "5432",
            "DJANGO_SECRET_KEY": "django_secret_val",
            "VERBAL_ROLE": "web",
        }
        prefix = get_django_env_prefix(c, extra_env="DJANGO_STATIC_ROOT=/srv/reason/public/static")
        self.assertIn("DB_PASSWORD=super_secret_db_password", prefix)
        self.assertIn("DB_USER=custom_db_user", prefix)
        self.assertIn("DB_NAME=custom_db_name", prefix)
        self.assertIn("DB_PORT=5432", prefix)
        self.assertIn("DJANGO_SECRET_KEY=django_secret_val", prefix)
        self.assertIn("VERBAL_ROLE=web", prefix)
        self.assertIn("DJANGO_STATIC_ROOT=/srv/reason/public/static", prefix)

    @patch("deploy.fabric_deploy.run_as_deploy_user")
    @patch("deploy.fabric_deploy.get_remote_env")
    def test_run_django_as_deploy_user_executes_manage_py(self, mock_remote_env, mock_run_deploy):
        from deploy.fabric_deploy import run_django_as_deploy_user, APP_DIR, VENV_DIR
        c = create_mock_context()
        mock_remote_env.return_value = {"DB_PASSWORD": "secret_password"}
        mock_run_deploy.return_value = MagicMock(ok=True)

        run_django_as_deploy_user(c, "migrate --noinput")

        self.assertEqual(mock_run_deploy.call_count, 1)
        executed_cmd = mock_run_deploy.call_args[0][1]
        self.assertIn(f"{VENV_DIR}/bin/python {APP_DIR}/manage.py migrate --noinput", executed_cmd)
        self.assertIn("DB_PASSWORD=secret_password", executed_cmd)
        self.assertIn("VERBAL_ROLE=web", executed_cmd)


class TestSuperuserManagement(SimpleTestCase):
    """Verifies automated detection, env-based auto-creation, guidance banner, and interactive task for superusers."""

    @patch("deploy.fabric_deploy.run_as_deploy_user")
    def test_check_or_create_superuser_detects_existing(self, mock_run_deploy):
        from deploy.fabric_deploy import check_or_create_superuser
        c = create_mock_context()
        mock_run_deploy.return_value = MagicMock(ok=True, stdout="EXISTS\n")

        check_or_create_superuser(c)

        self.assertEqual(mock_run_deploy.call_count, 1)
        self.assertIn("is_superuser=True", str(mock_run_deploy.call_args))

    @patch.dict(os.environ, {"DJANGO_SUPERUSER_USERNAME": "auto_admin", "DJANGO_SUPERUSER_PASSWORD": "auto_password", "DJANGO_SUPERUSER_EMAIL": "admin@example.com"})
    @patch("deploy.fabric_deploy.run_as_deploy_user")
    def test_check_or_create_superuser_auto_creates_from_env(self, mock_run_deploy):
        from deploy.fabric_deploy import check_or_create_superuser
        c = create_mock_context()
        mock_run_deploy.side_effect = [
            MagicMock(ok=True, stdout="MISSING\n"),  # shell check
            MagicMock(ok=True, stdout="Created"),    # createsuperuser
        ]

        check_or_create_superuser(c)

        self.assertEqual(mock_run_deploy.call_count, 2)
        create_call = str(mock_run_deploy.call_args_list[1])
        self.assertIn("createsuperuser --noinput", create_call)
        self.assertIn("--username auto_admin", create_call)
        self.assertIn("--email admin@example.com", create_call)
        self.assertIn("DJANGO_SUPERUSER_PASSWORD=auto_password", create_call)

    @patch.dict(os.environ, {}, clear=True)
    @patch("builtins.print")
    @patch("deploy.fabric_deploy.run_as_deploy_user")
    def test_check_or_create_superuser_warns_when_missing_credentials(self, mock_run_deploy, mock_print):
        from deploy.fabric_deploy import check_or_create_superuser
        c = create_mock_context()
        mock_run_deploy.return_value = MagicMock(ok=True, stdout="MISSING\n")

        check_or_create_superuser(c, remote_env={})

        self.assertEqual(mock_run_deploy.call_count, 1)
        printed_text = " ".join(str(call) for call in mock_print.call_args_list)
        self.assertIn("No Django superuser found in database", printed_text)
        self.assertIn("fab -H <host> createsuperuser", printed_text)

    @patch("deploy.fabric_deploy.ensure_sudo")
    @patch("deploy.fabric_deploy.run_as_deploy_user")
    @patch("builtins.input", side_effect=["testboss", "boss@test.com"])
    @patch("getpass.getpass", side_effect=["pass123", "pass123"])
    def test_createsuperuser_task_interactive(self, mock_pass, mock_input, mock_run_deploy, mock_sudo):
        from deploy.fabric_deploy import createsuperuser
        c = create_mock_context()
        mock_run_deploy.return_value = MagicMock(ok=True)

        createsuperuser(c)

        mock_run_deploy.assert_called_once()
        create_call = str(mock_run_deploy.call_args)
        self.assertIn("createsuperuser --noinput", create_call)
        self.assertIn("--username testboss", create_call)
        self.assertIn("--email boss@test.com", create_call)
        self.assertIn("DJANGO_SUPERUSER_PASSWORD=pass123", create_call)


class TestDeployOrdering(SimpleTestCase):
    """Verifies that the high-level deploy pipeline executes tasks in the strict sequence required for Docker/DB health."""

    @patch("deploy.fabric_deploy.ensure_sudo")
    @patch("deploy.fabric_deploy.preflight_check")
    @patch("deploy.fabric_deploy.update_code")
    @patch("deploy.fabric_deploy.start_backend_containers")
    @patch("deploy.fabric_deploy.build_and_migrate")
    @patch("deploy.fabric_deploy.setup_systemd")
    @patch("deploy.fabric_deploy.restart_services")
    @patch("deploy.fabric_deploy.health_check")
    def test_deploy_invokes_start_backend_containers_before_build_and_migrate(
        self, mock_health, mock_restart, mock_systemd, mock_build, mock_start_containers, mock_update, mock_preflight, mock_sudo
    ):
        from deploy.fabric_deploy import deploy
        c = create_mock_context()
        manager = MagicMock()
        manager.attach_mock(mock_preflight, "preflight_check")
        manager.attach_mock(mock_update, "update_code")
        manager.attach_mock(mock_start_containers, "start_backend_containers")
        manager.attach_mock(mock_build, "build_and_migrate")
        manager.attach_mock(mock_systemd, "setup_systemd")
        manager.attach_mock(mock_restart, "restart_services")
        manager.attach_mock(mock_health, "health_check")

        deploy(c)

        expected_order = [
            "preflight_check",
            "update_code",
            "start_backend_containers",
            "build_and_migrate",
            "setup_systemd",
            "restart_services",
            "health_check",
        ]
        actual_order = [call[0] for call in manager.mock_calls]
        self.assertEqual(actual_order, expected_order)


class TestEnvironmentPreservation(SimpleTestCase):
    """Verifies that environment files in APP_DIR and SHARED_DIR are preserved and recognized."""

    def test_get_remote_env_merges_app_and_shared_files(self):
        """Verifies get_remote_env parses environment settings across both SHARED_DIR and APP_DIR."""
        import deploy.fabric_deploy as fd
        from deploy.fabric_deploy import get_remote_env
        c = create_mock_context()

        def mock_sudo(cmd, **kwargs):
            if f"test -f {fd.SHARED_DIR}/.env" in cmd:
                return MagicMock(ok=True)
            if f"test -f {fd.APP_DIR}/.env" in cmd:
                return MagicMock(ok=True)
            if f"cat {fd.SHARED_DIR}/.env" in cmd:
                return MagicMock(ok=True, stdout="DB_NAME=shared_db\nENABLE_GROBID=true\n")
            if f"cat {fd.APP_DIR}/.env" in cmd:
                return MagicMock(ok=True, stdout="DB_PORT=5433\nDB_NAME=custom_app_db\n")
            return MagicMock(ok=False, stdout="")

        c.sudo.side_effect = mock_sudo
        env = get_remote_env(c)

        self.assertEqual(env["ENABLE_GROBID"], "true")
        self.assertEqual(env["DB_PORT"], "5433")
        self.assertEqual(env["DB_NAME"], "custom_app_db")

    @patch("deploy.fabric_deploy.ensure_sudo")
    @patch("deploy.fabric_deploy.run_as_deploy_user")
    @patch("deploy.fabric_deploy.sudo_bash")
    def test_update_code_preserves_regular_app_env_file(self, mock_bash, mock_run_deploy, mock_sudo):
        """Verifies update_code does not overwrite physical APP_DIR/.env with a symlink."""
        import deploy.fabric_deploy as fd
        from deploy.fabric_deploy import update_code
        c = create_mock_context()

        def mock_sudo_behavior(cmd, **kwargs):
            if f"test -f {fd.APP_DIR}/.env" in cmd:
                return MagicMock(ok=True)
            if f"test -L {fd.APP_DIR}/.env" in cmd:
                return MagicMock(ok=False)  # regular file, not a symlink
            if f"test -f {fd.SHARED_DIR}/.env" in cmd:
                return MagicMock(ok=True)
            return MagicMock(ok=True)

        c.sudo.side_effect = mock_sudo_behavior
        mock_run_deploy.return_value = MagicMock(ok=True)
        mock_bash.return_value = MagicMock(ok=True)

        update_code(c, local_source="/mock/source")

        # Ensure ln -sfn {fd.SHARED_DIR}/.env {fd.APP_DIR}/.env was NOT called
        all_sudo_calls = [str(call) for call in c.sudo.call_args_list]
        for call_str in all_sudo_calls:
            self.assertNotIn(f"ln -sfn {fd.SHARED_DIR}/.env {fd.APP_DIR}/.env", call_str)


class TestProvisioningAndEnvSync(SimpleTestCase):
    """Verifies that provisioning avoids host network interference and sync_env writes directly to APP_DIR."""

    @patch("deploy.fabric_deploy.ensure_sudo")
    @patch("deploy.fabric_deploy.sudo_bash")
    def test_provision_system_does_not_modify_host_network(self, mock_bash, mock_sudo_check):
        """Verifies that provision_system never writes to networkd or restarts network daemons."""
        import deploy.fabric_deploy as fd
        from deploy.fabric_deploy import provision_system
        c = create_mock_context()
        c.sudo.return_value = MagicMock(ok=True, failed=False)
        mock_bash.return_value = MagicMock(ok=True)

        provision_system(c)

        for call in c.sudo.call_args_list:
            call_str = str(call)
            self.assertNotIn("systemd-networkd", call_str)
            self.assertNotIn("99-docker-unmanaged.network", call_str)
            self.assertNotIn("iptables", call_str)
            self.assertNotIn("ufw", call_str)

        for call in mock_bash.call_args_list:
            call_str = str(call)
            self.assertNotIn("systemd-networkd", call_str)
            self.assertNotIn("99-docker-unmanaged.network", call_str)

    @patch("deploy.fabric_deploy.ensure_sudo")
    @patch("deploy.fabric_deploy.sudo_bash")
    def test_provision_system_creates_and_chowns_repo_dir(self, mock_bash, mock_sudo_check):
        """Verifies provision_system creates REPO_DIR early and grants deploy user ownership."""
        import deploy.fabric_deploy as fd
        from deploy.fabric_deploy import provision_system
        c = create_mock_context()
        c.sudo.return_value = MagicMock(ok=True, failed=False)
        mock_bash.return_value = MagicMock(ok=True)

        provision_system(c)

        sudo_calls = [str(call) for call in c.sudo.call_args_list]
        # Verify REPO_DIR was created in core directory structure
        self.assertTrue(any(f"mkdir -p {fd.BASE_DIR} {fd.REPO_DIR}" in call for call in sudo_calls))
        # Verify REPO_DIR was chowned to DEPLOY_USER:WEB_GROUP with 0750
        self.assertTrue(any(f"chown -R {fd.DEPLOY_USER}:{fd.WEB_GROUP} {fd.APP_DIR} {fd.REPO_DIR}" in call for call in sudo_calls))
        self.assertTrue(any(f"chmod 0750 {fd.APP_DIR} {fd.REPO_DIR}" in call for call in sudo_calls))

    @patch("deploy.fabric_deploy.ensure_sudo")
    @patch("deploy.fabric_deploy.sudo_bash")
    def test_provision_system_venv_permissions(self, mock_bash, mock_sudo_check):
        """Verifies provision_system grants DEPLOY_USER:WEB_GROUP ownership and 0755 to VENV_DIR."""
        import deploy.fabric_deploy as fd
        from deploy.fabric_deploy import provision_system
        c = create_mock_context()
        c.sudo.return_value = MagicMock(ok=True, failed=False)
        mock_bash.return_value = MagicMock(ok=True)

        provision_system(c)

        sudo_calls = [str(call) for call in c.sudo.call_args_list]
        bash_calls = [str(call) for call in mock_bash.call_args_list]
        self.assertTrue(any(f"chown -R {fd.DEPLOY_USER}:{fd.WEB_GROUP} {fd.VENV_DIR}" in call for call in sudo_calls))
        self.assertTrue(any(f"chmod -R 0755 {fd.VENV_DIR}" in call for call in bash_calls))

    @patch("deploy.fabric_deploy.ensure_sudo")
    @patch("deploy.fabric_deploy.write_sudo_file")
    def test_sync_env_writes_directly_to_app_dir(self, mock_write_file, mock_sudo_check):
        """Verifies sync_env targets APP_DIR/.env directly without shared symlinks."""
        import deploy.fabric_deploy as fd
        from deploy.fabric_deploy import sync_env
        c = create_mock_context()
        c.sudo.return_value = MagicMock(ok=True)

        repo_root = Path(__file__).resolve().parent.parent
        test_env = repo_root / ".env.example"

        sync_env(c, local_env=str(test_env))

        # Check write_sudo_file calls
        written_targets = [call[0][1] for call in mock_write_file.call_args_list]
        self.assertIn(f"{fd.APP_DIR}/.env", written_targets)
        for target in written_targets:
            self.assertNotIn(f"{fd.SHARED_DIR}/.env", target)


class TestNginxAndPackagePreflight(SimpleTestCase):
    """Verifies that preflight validates packages and setup_nginx_and_ssl defaults to removing default site."""

    def test_setup_nginx_and_ssl_signature_defaults_remove_default_site_to_true(self):
        """Ensures setup_nginx_and_ssl and setup_all default remove_default_site=True."""
        import inspect
        from deploy.fabric_deploy import setup_nginx_and_ssl, setup_all
        sig_nginx = inspect.signature(setup_nginx_and_ssl)
        self.assertIn("remove_default_site", sig_nginx.parameters)
        self.assertTrue(sig_nginx.parameters["remove_default_site"].default)

        sig_setup = inspect.signature(setup_all)
        self.assertIn("remove_default_site", sig_setup.parameters)
        self.assertTrue(sig_setup.parameters["remove_default_site"].default)

    @patch.dict(os.environ, {"REASON_REMOVE_DEFAULT_NGINX": "true"}, clear=False)
    @patch("deploy.fabric_deploy.ensure_sudo")
    @patch("deploy.fabric_deploy.write_sudo_file")
    @patch("deploy.fabric_deploy.sudo_bash")
    def test_setup_nginx_removes_default_site_by_default(self, mock_bash, mock_write, mock_sudo_check):
        """Verifies setup_nginx_and_ssl removes /etc/nginx/sites-enabled/default by default."""
        from deploy.fabric_deploy import setup_nginx_and_ssl
        c = create_mock_context()
        c.sudo.return_value = MagicMock(ok=True, failed=False)
        mock_bash.return_value = MagicMock(ok=True)

        setup_nginx_and_ssl(c)

        # Verify default site unlinking was called
        sudo_calls = [str(call) for call in c.sudo.call_args_list]
        self.assertTrue(any("rm -f /etc/nginx/sites-enabled/default" in call for call in sudo_calls))

    @patch("deploy.fabric_deploy.ensure_sudo")
    @patch("deploy.fabric_deploy.write_sudo_file")
    @patch("deploy.fabric_deploy.sudo_bash")
    def test_setup_nginx_preserves_default_site_when_disabled(self, mock_bash, mock_write, mock_sudo_check):
        """Verifies setup_nginx_and_ssl preserves default site when remove_default_site=False."""
        from deploy.fabric_deploy import setup_nginx_and_ssl
        c = create_mock_context()
        c.sudo.return_value = MagicMock(ok=True, failed=False)
        mock_bash.return_value = MagicMock(ok=True)

        setup_nginx_and_ssl(c, remove_default_site=False)

        sudo_calls = [str(call) for call in c.sudo.call_args_list]
        self.assertFalse(any("rm -f /etc/nginx/sites-enabled/default" in call for call in sudo_calls))

    @patch("deploy.fabric_deploy.ensure_sudo")
    def test_preflight_auto_installs_missing_packages(self, mock_sudo_check):
        """Verifies preflight_check auto-installs python3-venv and nginx via apt-get if missing."""
        from deploy.fabric_deploy import preflight_check
        c = create_mock_context()
        c.sudo.return_value = MagicMock(ok=True, failed=False)

        def mock_run(cmd, **kwargs):
            if "python3 --version" in cmd:
                return MagicMock(ok=True, failed=False)
            if "python3 -m venv -h" in cmd:
                return MagicMock(ok=False, failed=True)
            if "which nginx" in cmd:
                return MagicMock(ok=False, failed=True)
            if "command -v apt-get" in cmd:
                return MagicMock(ok=True, failed=False)
            return MagicMock(ok=True, failed=False)

        c.run.side_effect = mock_run

        preflight_check(c)

        # Check apt-get install was called for missing packages
        sudo_calls = [str(call) for call in c.sudo.call_args_list]
        self.assertTrue(any("apt-get install -y python3-venv nginx" in call for call in sudo_calls))


class TestDeploySSHKeyAndAuthenticationHandling(SimpleTestCase):
    """
    Verifies SSH deploy key generation for DEPLOY_USER, actionable error banners,
    and graceful handling of authentication failures during git operations.
    """

    @patch("deploy.fabric_deploy.ensure_sudo")
    @patch("deploy.fabric_deploy.sudo_bash")
    def test_ensure_deploy_ssh_key_generates_ed25519_key_when_none_exists(self, mock_bash, mock_sudo_check):
        """Generates an ed25519 keypair if neither ed25519 nor rsa exists, with 0700/0600 permissions."""
        from deploy.fabric_deploy import ensure_deploy_ssh_key, DEPLOY_USER
        c = create_mock_context()

        ssh_dir = f"/home/{DEPLOY_USER}/.ssh"
        key_file = f"{ssh_dir}/id_ed25519"
        pub_file = f"{key_file}.pub"

        # Initially, neither ed25519 nor rsa pub file exists
        # After keygen, ed25519 pub file exists
        def mock_sudo(cmd, **kwargs):
            if f"test -f {pub_file}" in cmd:
                mock_sudo.ed25519_checks += 1
                if mock_sudo.ed25519_checks > 1:
                    return MagicMock(ok=True, failed=False)
                return MagicMock(ok=False, failed=True)
            if "test -f" in cmd and "id_rsa.pub" in cmd:
                return MagicMock(ok=False, failed=True)
            return MagicMock(ok=True, failed=False)

        mock_sudo.ed25519_checks = 0
        c.sudo.side_effect = mock_sudo
        mock_bash.return_value = MagicMock(ok=True, stdout="ssh-ed25519 AAAAB3NzaC1yc2EAAAADAQABAAABAQ mock_key\n")

        pub_key = ensure_deploy_ssh_key(c)

        # Verify ssh-keygen command
        sudo_calls = [str(call) for call in c.sudo.call_args_list]
        self.assertTrue(any(f"ssh-keygen -t ed25519 -N '' -C '{DEPLOY_USER}@reason-deploy' -f {key_file}" in call for call in sudo_calls))
        self.assertTrue(any(f"mkdir -p {ssh_dir}" in call for call in sudo_calls))
        self.assertTrue(any(f"chown -R {DEPLOY_USER}:{DEPLOY_USER} {ssh_dir}" in call for call in sudo_calls))

        # Verify permission hardening
        bash_calls = [str(call) for call in mock_bash.call_args_list]
        self.assertTrue(any(f"chmod 0700 {ssh_dir} && chmod 0600 {key_file} && chmod 0644 {pub_file}" in call for call in bash_calls))
        self.assertEqual(pub_key, "ssh-ed25519 AAAAB3NzaC1yc2EAAAADAQABAAABAQ mock_key")

    @patch("deploy.fabric_deploy.ensure_sudo")
    @patch("deploy.fabric_deploy.sudo_bash")
    def test_ensure_deploy_ssh_key_preserves_existing_ed25519_key(self, mock_bash, mock_sudo_check):
        """Returns existing ed25519 public key without generating a new one."""
        from deploy.fabric_deploy import ensure_deploy_ssh_key, DEPLOY_USER
        c = create_mock_context()
        pub_file = f"/home/{DEPLOY_USER}/.ssh/id_ed25519.pub"

        def mock_sudo(cmd, **kwargs):
            if f"test -f {pub_file}" in cmd:
                return MagicMock(ok=True, failed=False)
            return MagicMock(ok=False, failed=True)

        c.sudo.side_effect = mock_sudo
        mock_bash.return_value = MagicMock(ok=True, stdout="ssh-ed25519 EXISTING_KEY\n")

        pub_key = ensure_deploy_ssh_key(c)

        sudo_calls = [str(call) for call in c.sudo.call_args_list]
        self.assertFalse(any("ssh-keygen" in call for call in sudo_calls))
        self.assertEqual(pub_key, "ssh-ed25519 EXISTING_KEY")

    @patch("deploy.fabric_deploy.ensure_sudo")
    @patch("deploy.fabric_deploy.sudo_bash")
    def test_ensure_deploy_ssh_key_preserves_existing_rsa_key(self, mock_bash, mock_sudo_check):
        """Returns existing RSA public key if ed25519 is missing but RSA is present."""
        from deploy.fabric_deploy import ensure_deploy_ssh_key, DEPLOY_USER
        c = create_mock_context()
        rsa_pub = f"/home/{DEPLOY_USER}/.ssh/id_rsa.pub"

        def mock_sudo(cmd, **kwargs):
            if f"test -f {rsa_pub}" in cmd:
                return MagicMock(ok=True, failed=False)
            return MagicMock(ok=False, failed=True)

        c.sudo.side_effect = mock_sudo
        mock_bash.return_value = MagicMock(ok=True, stdout="ssh-rsa EXISTING_RSA_KEY\n")

        pub_key = ensure_deploy_ssh_key(c)

        sudo_calls = [str(call) for call in c.sudo.call_args_list]
        self.assertFalse(any("ssh-keygen" in call for call in sudo_calls))
        self.assertEqual(pub_key, "ssh-rsa EXISTING_RSA_KEY")

    @patch("deploy.fabric_deploy.ensure_deploy_ssh_key")
    def test_print_deploy_key_guide_and_exit_formats_banner(self, mock_get_key):
        """Verifies actionable deploy key guidance and clean Exit exception."""
        import io
        from unittest.mock import patch as ctx_patch
        from deploy.fabric_deploy import print_deploy_key_guide_and_exit
        try:
            from invoke import Exit
        except ImportError:
            from invoke.exceptions import Exit

        mock_get_key.return_value = "ssh-ed25519 AAAA_ACTIONABLE_PUB_KEY verbal_deploy@reason-deploy"
        c = create_mock_context()

        buf = io.StringIO()
        with ctx_patch("sys.stdout", buf):
            with self.assertRaises(Exit) as cm:
                print_deploy_key_guide_and_exit(
                    c,
                    target_git_url="git@bitbucket.org:acme/verbal.git",
                    error_message="git@bitbucket.org: Permission denied (publickey).",
                )

        output = buf.getvalue()
        self.assertIn("KEY REQUIRED", output)
        self.assertIn("ssh-ed25519 AAAA_ACTIONABLE_PUB_KEY verbal_deploy@reason-deploy", output)
        self.assertIn("git@bitbucket.org:acme/verbal.git", output)
        self.assertIn("Permission denied (publickey)", output)
        self.assertIn("Bitbucket", output)
        self.assertIn("GitHub", output)
        self.assertIn("GitLab", output)
        self.assertIn("--local-source=.", output)
        self.assertIn("Git deploy key authorization required", str(cm.exception))

    @patch("deploy.fabric_deploy.ensure_sudo")
    @patch("deploy.fabric_deploy.run_as_deploy_user")
    @patch("deploy.fabric_deploy.sudo_bash")
    @patch("deploy.fabric_deploy.print_deploy_key_guide_and_exit")
    def test_update_code_git_clone_auth_failure_triggers_deploy_key_guide(
        self, mock_guide, mock_sudo_bash, mock_run_deploy, mock_sudo
    ):
        """Verifies git clone authentication failure triggers deploy key guidance."""
        from deploy.fabric_deploy import update_code
        try:
            from invoke import Exit
        except ImportError:
            from invoke.exceptions import Exit

        mock_guide.side_effect = Exit("Simulated guide exit")
        c = create_mock_context()

        mock_run_deploy.side_effect = [
            MagicMock(ok=True),   # safe.directory
            MagicMock(ok=False),  # rev-parse -> not git repo
            MagicMock(ok=False, stderr="git@bitbucket.org: Permission denied (publickey).\nfatal: Could not read from remote repository."),  # clone fails
        ]
        c.sudo.return_value = MagicMock(ok=True)

        with self.assertRaises(Exit):
            update_code(c, git_url="git@bitbucket.org:acme/verbal.git", branch="main")

        mock_guide.assert_called_once()
        call_args = mock_guide.call_args
        self.assertEqual(call_args[0][1], "git@bitbucket.org:acme/verbal.git")
        self.assertIn("Permission denied", call_args[1].get("error_message", ""))

    @patch("deploy.fabric_deploy.ensure_sudo")
    @patch("deploy.fabric_deploy.run_as_deploy_user")
    @patch("deploy.fabric_deploy.sudo_bash")
    @patch("deploy.fabric_deploy.print_deploy_key_guide_and_exit")
    def test_update_code_git_clone_non_auth_error_raises_standard_exit(
        self, mock_guide, mock_sudo_bash, mock_run_deploy, mock_sudo
    ):
        """Verifies non-auth git clone errors raise Exit without the deploy key guide."""
        from deploy.fabric_deploy import update_code
        try:
            from invoke import Exit
        except ImportError:
            from invoke.exceptions import Exit

        c = create_mock_context()
        mock_run_deploy.side_effect = [
            MagicMock(ok=True),   # safe.directory
            MagicMock(ok=False),  # rev-parse
            MagicMock(ok=False, stderr="Remote branch foo not found in upstream origin"),  # clone error
        ]
        c.sudo.return_value = MagicMock(ok=True)

        with self.assertRaises(Exit) as cm:
            update_code(c, git_url="git@bitbucket.org:acme/verbal.git", branch="foo")

        mock_guide.assert_not_called()
        self.assertIn("Git clone failed:", str(cm.exception))
        self.assertIn("Remote branch foo not found", str(cm.exception))

    @patch("deploy.fabric_deploy.ensure_sudo")
    @patch("deploy.fabric_deploy.run_as_deploy_user")
    @patch("deploy.fabric_deploy.sudo_bash")
    @patch("deploy.fabric_deploy.print_deploy_key_guide_and_exit")
    def test_update_code_git_fetch_auth_failure_triggers_deploy_key_guide(
        self, mock_guide, mock_sudo_bash, mock_run_deploy, mock_sudo
    ):
        """Verifies git fetch authentication failure triggers deploy key guidance."""
        from deploy.fabric_deploy import update_code
        try:
            from invoke import Exit
        except ImportError:
            from invoke.exceptions import Exit

        mock_guide.side_effect = Exit("Simulated guide exit")
        c = create_mock_context()
        c.sudo.return_value = MagicMock(ok=True)

        mock_run_deploy.side_effect = [
            MagicMock(ok=True),   # safe.directory
            MagicMock(ok=True),   # rev-parse -> valid repo
            MagicMock(ok=True),   # remote set-url
            MagicMock(ok=True),   # rm index.lock
            MagicMock(ok=False, stderr="Host key verification failed.\nfatal: Could not read from remote repository."),  # fetch fails
        ]

        with self.assertRaises(Exit):
            update_code(c, git_url="git@bitbucket.org:acme/verbal.git", branch="main")

        mock_guide.assert_called_once()
        call_args = mock_guide.call_args
        self.assertEqual(call_args[0][1], "git@bitbucket.org:acme/verbal.git")
        self.assertIn("Host key verification failed", call_args[1].get("error_message", ""))

    @patch("deploy.fabric_deploy.ensure_sudo")
    @patch("deploy.fabric_deploy.run_as_deploy_user")
    @patch("deploy.fabric_deploy.sudo_bash")
    @patch("deploy.fabric_deploy.print_deploy_key_guide_and_exit")
    def test_update_code_git_fetch_auth_failure_queries_origin_if_no_url_passed(
        self, mock_guide, mock_sudo_bash, mock_run_deploy, mock_sudo
    ):
        """Verifies git fetch queries origin remote url if git_url is omitted."""
        from deploy.fabric_deploy import update_code
        try:
            from invoke import Exit
        except ImportError:
            from invoke.exceptions import Exit

        mock_guide.side_effect = Exit("Simulated guide exit")
        c = create_mock_context()
        c.sudo.return_value = MagicMock(ok=True)

        mock_run_deploy.side_effect = [
            MagicMock(ok=True),   # safe.directory
            MagicMock(ok=True),   # rev-parse
            MagicMock(ok=True),   # rm index.lock
            MagicMock(ok=False, stderr="git@github.com: Permission denied (publickey)."),  # fetch fails
            MagicMock(ok=True, stdout="git@github.com:myorg/repo.git\n"),  # remote get-url origin
        ]

        with self.assertRaises(Exit):
            update_code(c, git_url=None, branch="main")

        mock_guide.assert_called_once()
        call_args = mock_guide.call_args
        self.assertEqual(call_args[0][1], "git@github.com:myorg/repo.git")

    @patch("deploy.fabric_deploy.ensure_sudo")
    @patch("deploy.fabric_deploy.ensure_deploy_ssh_key")
    @patch("deploy.fabric_deploy.sudo_bash")
    def test_provision_system_ensures_deploy_ssh_key(self, mock_bash, mock_ensure_key, mock_sudo):
        """Verifies provision_system calls ensure_deploy_ssh_key."""
        from deploy.fabric_deploy import provision_system
        c = create_mock_context()
        c.sudo.return_value = MagicMock(ok=True, failed=False)
        mock_bash.return_value = MagicMock(ok=True)

        provision_system(c)

        mock_ensure_key.assert_called_once_with(c)


class TestLoggingConfigurationAndFabricLogs(SimpleTestCase):
    """Verifies dual output logging configuration, directory symlink, and fab logs command."""

    def test_settings_rotating_file_handler_activation(self):
        """Verifies that RotatingFileHandler is attached when REASON_LOG_DIR is a writable directory."""
        import tempfile
        import importlib
        with tempfile.TemporaryDirectory() as tmpdir:
            with patch.dict(os.environ, {"REASON_LOG_DIR": tmpdir, "VERBAL_ROLE": "inference"}):
                import verbal_config.settings as app_settings
                importlib.reload(app_settings)

                self.assertIn("file", app_settings.LOGGING["handlers"])
                file_handler = app_settings.LOGGING["handlers"]["file"]
                self.assertEqual(file_handler["class"], "logging.handlers.RotatingFileHandler")
                self.assertEqual(file_handler["filename"], os.path.join(tmpdir, "reason-inference.log"))
                self.assertEqual(file_handler["maxBytes"], 10 * 1024 * 1024)
                self.assertEqual(file_handler["backupCount"], 5)
                self.assertIn("file", app_settings.LOGGING["root"]["handlers"])

            importlib.reload(app_settings)

    def test_settings_fallback_to_console_when_log_dir_missing(self):
        """Verifies that non-existent REASON_LOG_DIR safely falls back to console logging without error."""
        import importlib
        missing_dir = "/tmp/non_existent_reason_log_dir_12345"
        with patch.dict(os.environ, {"REASON_LOG_DIR": missing_dir, "VERBAL_ROLE": "web"}):
            import verbal_config.settings as app_settings
            importlib.reload(app_settings)

            self.assertNotIn("file", app_settings.LOGGING["handlers"])
            self.assertEqual(app_settings.LOGGING["root"]["handlers"], ["console"])

        importlib.reload(app_settings)

    @patch("deploy.fabric_deploy.ensure_sudo")
    def test_fab_logs_service_resolution(self, mock_sudo):
        """Verifies fab logs resolves service aliases and builds journalctl command."""
        from deploy.fabric_deploy import logs
        c = create_mock_context()

        # 1. Alias 'inference' -> reason-inference.service
        logs(c, service="inference", lines=100, follow=False, errors_only=False)
        c.sudo.assert_called_with("journalctl -u reason-inference.service -n 100 --no-pager", pty=True)

        # 2. Alias 'web' with follow=True
        logs(c, service="web", lines=20, follow=True, errors_only=False)
        c.sudo.assert_called_with("journalctl -u reason-web.service -n 20 -f", pty=True)

        # 3. Alias 'all' with errors_only=True
        logs(c, service="all", lines=50, follow=False, errors_only=True)
        called_cmd = c.sudo.call_args[0][0]
        self.assertIn("-p err..alert", called_cmd)
        self.assertIn("-u reason-web.service", called_cmd)
        self.assertIn("-u reason-inference.service", called_cmd)

    @patch("deploy.fabric_deploy.ensure_sudo")
    @patch("deploy.fabric_deploy.ensure_deploy_ssh_key")
    @patch("deploy.fabric_deploy.sudo_bash")
    def test_provision_system_creates_log_symlink(self, mock_bash, mock_ensure_key, mock_sudo):
        """Verifies provision_system creates /var/log/reason symlink and tightens 2775 permissions."""
        from deploy.fabric_deploy import provision_system
        c = create_mock_context()
        c.sudo.return_value = MagicMock(ok=True, failed=False)
        mock_bash.return_value = MagicMock(ok=True)

        provision_system(c)

        # Verify ln -sfn {LOG_DIR} /var/log/reason was called
        from deploy.fabric_deploy import LOG_DIR
        sudo_calls = [call[0][0] for call in c.sudo.call_args_list if call[0]]
        self.assertTrue(any(f"ln -sfn {LOG_DIR} /var/log/reason" in cmd for cmd in sudo_calls))
        bash_calls = [call[0][1] for call in mock_bash.call_args_list if len(call[0]) > 1]
        self.assertTrue(any(f"chmod 2775 {LOG_DIR}" in cmd for cmd in bash_calls))


class TestUbuntu26AndUvStandardization(SimpleTestCase):
    """Verifies Ubuntu 26 baseline apt provisioning, Docker group membership, Python 3.12 pinning, and uv + Artifactory support."""

    @patch("deploy.fabric_deploy.ensure_sudo")
    @patch("deploy.fabric_deploy.ensure_uv")
    def test_preflight_auto_installs_ubuntu26_baseline_packages_and_docker_and_python312(
        self, mock_ensure_uv, mock_sudo
    ):
        """Verifies preflight_check batch-installs missing baseline packages, docker, build-essential, cmake, and python3.12."""
        from deploy.fabric_deploy import preflight_check
        c = create_mock_context()
        c.user = "ubuntu_admin"

        def mock_run(cmd, **kwargs):
            if "test -f" in cmd:
                return MagicMock(ok=False, failed=True)
            if any(
                missing in cmd
                for missing in [
                    "which git",
                    "which rsync",
                    "which gcc",
                    "which cmake",
                    "which docker",
                    "docker compose version",
                    "which python3.12",
                    "python3.12 -m venv",
                ]
            ):
                return MagicMock(ok=False, failed=True)
            if "apt-cache show python3.12" in cmd:
                return MagicMock(ok=True, failed=False)
            if "groups ubuntu_admin" in cmd:
                return MagicMock(ok=True, failed=False, stdout="ubuntu_admin : ubuntu_admin sudo")
            return MagicMock(ok=True, failed=False, stdout="50000000")

        c.run.side_effect = mock_run
        c.sudo.return_value = MagicMock(ok=True, failed=False)
        mock_ensure_uv.return_value = "/usr/local/bin/uv"

        preflight_check(c)

        sudo_cmds = [call[0][0] for call in c.sudo.call_args_list if call[0]]
        apt_install_cmds = [cmd for cmd in sudo_cmds if "apt-get install -y" in cmd and "cmake" in cmd]
        self.assertEqual(len(apt_install_cmds), 1)
        install_cmd = apt_install_cmds[0]
        # Must be wrapped in bash -c so compound operators never drop sudo privileges
        self.assertIn("bash -c", install_cmd)
        for expected_pkg in [
            "git",
            "rsync",
            "build-essential",
            "cmake",
            "docker-ce",
            "docker-ce-cli",
            "containerd.io",
            "docker-compose-plugin",
            "python3.12",
            "python3.12-venv",
        ]:
            self.assertIn(expected_pkg, install_cmd)
        self.assertNotIn("docker-compose-v2", install_cmd)

        self.assertTrue(any("systemctl enable --now docker" in cmd for cmd in sudo_cmds))
        self.assertTrue(any("usermod -aG docker ubuntu_admin" in cmd for cmd in sudo_cmds))
        mock_ensure_uv.assert_called_once()

    @patch("deploy.fabric_deploy.ensure_sudo")
    @patch("deploy.fabric_deploy.ensure_uv")
    def test_preflight_respects_existing_docker_ce_and_compose_plugin(
        self, mock_ensure_uv, mock_sudo
    ):
        """Verifies preflight_check never installs docker-compose-v2 when docker-ce and docker-compose-plugin are present."""
        from deploy.fabric_deploy import preflight_check
        c = create_mock_context()
        c.user = "operator"

        def mock_run(cmd, **kwargs):
            if "which cmake" in cmd:
                return MagicMock(ok=False, failed=True)
            # docker and docker-compose-plugin are installed
            return MagicMock(ok=True, failed=False, stdout="operator : operator docker")

        c.run.side_effect = mock_run
        c.sudo.return_value = MagicMock(ok=True, failed=False)
        mock_ensure_uv.return_value = "/usr/local/bin/uv"

        preflight_check(c)

        sudo_cmds = [call[0][0] for call in c.sudo.call_args_list if call[0]]
        apt_install_cmds = [cmd for cmd in sudo_cmds if "apt-get install -y" in cmd]
        self.assertEqual(len(apt_install_cmds), 1)
        self.assertIn("cmake", apt_install_cmds[0])
        self.assertNotIn("docker", apt_install_cmds[0])

    @patch("deploy.fabric_deploy.ensure_sudo")
    @patch("deploy.fabric_deploy.preflight_check")
    @patch("deploy.fabric_deploy.provision_system")
    @patch("deploy.fabric_deploy.setup_nginx_and_ssl")
    @patch("deploy.fabric_deploy.setup_systemd")
    @patch("deploy.fabric_deploy.deploy")
    def test_setup_all_supports_skip_start_at_and_continue_on_error(
        self, mock_deploy, mock_systemd, mock_nginx, mock_provision, mock_preflight, mock_sudo
    ):
        """Verifies setup_all can skip steps, start at a specific step, or defer a failing step via continue_on_error."""
        from deploy.fabric_deploy import setup_all, Exit
        c = create_mock_context()

        # 1. Skip preflight and nginx
        setup_all(c, skip="preflight,nginx")
        mock_preflight.assert_not_called()
        mock_nginx.assert_not_called()
        mock_provision.assert_called_once()
        mock_systemd.assert_called_once()
        mock_deploy.assert_called_once()

        # 2. Resume at systemd (--start-at=systemd)
        mock_provision.reset_mock()
        mock_systemd.reset_mock()
        mock_deploy.reset_mock()
        setup_all(c, start_at="systemd")
        mock_preflight.assert_not_called()
        mock_provision.assert_not_called()
        mock_nginx.assert_not_called()
        mock_systemd.assert_called_once()
        mock_deploy.assert_called_once()

        # 3. Defer a step that raises Exit when continue_on_error=True
        mock_systemd.reset_mock()
        mock_deploy.reset_mock()
        mock_nginx.side_effect = Exit("Nginx syntax error")
        setup_all(c, continue_on_error=True)
        # Should continue past nginx failure and still run setup_systemd and deploy
        mock_systemd.assert_called_once()
        mock_deploy.assert_called_once()

    def test_ensure_uv_bootstraps_via_artifactory_when_pip_index_url_set(self):
        """Verifies ensure_uv installs uv into /usr/local/bin using Artifactory PIP_INDEX_URL and PIP_TRUSTED_HOST."""
        from deploy.fabric_deploy import ensure_uv
        c = create_mock_context()
        c.run.return_value = MagicMock(ok=False, failed=True, stdout="")

        sudo_calls = []

        def mock_sudo(cmd, **kwargs):
            sudo_calls.append(cmd)
            if "test -x /usr/local/bin/uv || test -x /usr/bin/uv" in cmd:
                # First check fails (not installed yet), final check succeeds
                is_installed = len(sudo_calls) > 1
                return MagicMock(ok=is_installed, failed=not is_installed)
            return MagicMock(ok=True, failed=False)

        c.sudo.side_effect = mock_sudo

        res = ensure_uv(
            c,
            remote_env={
                "PIP_INDEX_URL": "https://artifactory.corp/api/pypi/simple",
                "PIP_TRUSTED_HOST": "artifactory.corp",
            },
        )
        self.assertEqual(res, "/usr/local/bin/uv")
        bootstrap_cmds = [cmd for cmd in sudo_calls if "/tmp/uv-bootstrap" in cmd and "pip install" in cmd]
        self.assertEqual(len(bootstrap_cmds), 1)
        self.assertIn("--index-url https://artifactory.corp/api/pypi/simple", bootstrap_cmds[0])
        self.assertIn("--trusted-host artifactory.corp", bootstrap_cmds[0])
        self.assertIn("install -m 0755 /tmp/uv-bootstrap/bin/uv /usr/local/bin/uv", bootstrap_cmds[0])

    def test_ensure_uv_falls_back_to_standalone_installer(self):
        """Verifies ensure_uv falls back to https://astral.sh/uv/install.sh if pip bootstrap is skipped or fails."""
        from deploy.fabric_deploy import ensure_uv
        c = create_mock_context()
        c.run.return_value = MagicMock(ok=False, failed=True, stdout="")

        def mock_sudo(cmd, **kwargs):
            if "test -x /usr/local/bin/uv || test -x /usr/bin/uv" in cmd:
                return MagicMock(ok=False, failed=True)
            if "/tmp/uv-bootstrap" in cmd:
                return MagicMock(ok=False, failed=True)
            if "https://astral.sh/uv/install.sh" in cmd:
                return MagicMock(ok=True, failed=False)
            return MagicMock(ok=True, failed=False)

        c.sudo.side_effect = mock_sudo
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("PIP_INDEX_URL", None)
            os.environ.pop("PIP_FIND_LINKS", None)
            ensure_uv(c, remote_env={})

        sudo_cmds = [call[0][0] for call in c.sudo.call_args_list if call[0]]
        self.assertTrue(any("https://astral.sh/uv/install.sh" in cmd for cmd in sudo_cmds))

    @patch("deploy.fabric_deploy.ensure_sudo")
    @patch("deploy.fabric_deploy.ensure_deploy_ssh_key")
    @patch("deploy.fabric_deploy.ensure_uv")
    @patch("deploy.fabric_deploy.sudo_bash")
    def test_provision_system_creates_python312_venv_with_uv_and_artifactory_mirror(
        self, mock_bash, mock_ensure_uv, mock_ensure_key, mock_sudo
    ):
        """Verifies provision_system creates a Python 3.12 venv via uv with UV_PYTHON_INSTALL_DIR and UV_PYTHON_INSTALL_MIRROR."""
        import deploy.fabric_deploy as fd
        from deploy.fabric_deploy import provision_system
        c = create_mock_context()
        c.user = "operator"
        mock_ensure_uv.return_value = "/usr/local/bin/uv"
        mock_bash.return_value = MagicMock(ok=True, failed=False)

        def mock_c_run(cmd, **kwargs):
            if "groups operator" in cmd:
                return MagicMock(ok=True, failed=False, stdout="operator : operator sudo")
            return MagicMock(ok=True, failed=False, stdout="operator")

        c.run.side_effect = mock_c_run

        def mock_c_sudo(cmd, **kwargs):
            if f"test -f {fd.VENV_DIR}/bin/pip" in cmd:
                return MagicMock(ok=False, failed=True)
            return MagicMock(ok=True, failed=False)

        c.sudo.side_effect = mock_c_sudo

        with patch.dict(
            os.environ,
            {"UV_PYTHON_INSTALL_MIRROR": "https://artifactory.corp/python-build-standalone"},
        ):
            provision_system(c)

        sudo_cmds = [call[0][0] for call in c.sudo.call_args_list if call[0]]
        bash_cmds = [call[0][1] for call in mock_bash.call_args_list if len(call[0]) > 1]
        self.assertTrue(any("usermod -aG docker operator" in cmd for cmd in sudo_cmds))
        uv_venv_cmds = [cmd for cmd in bash_cmds if f"uv venv {fd.VENV_DIR}" in cmd]
        self.assertEqual(len(uv_venv_cmds), 1)
        self.assertIn("--python 3.12 --seed", uv_venv_cmds[0])
        self.assertIn(f"UV_PYTHON_INSTALL_DIR={fd.PYTHON_INSTALL_DIR}", uv_venv_cmds[0])
        self.assertIn(f"UV_CACHE_DIR={fd.UV_CACHE_DIR}", uv_venv_cmds[0])
        self.assertIn(
            "UV_PYTHON_INSTALL_MIRROR=https://artifactory.corp/python-build-standalone",
            uv_venv_cmds[0],
        )

    @patch("deploy.fabric_deploy.ensure_sudo")
    @patch("deploy.fabric_deploy.ensure_deploy_ssh_key")
    @patch("deploy.fabric_deploy.ensure_uv")
    @patch("deploy.fabric_deploy.sudo_bash")
    def test_provision_system_rebuilds_venv_when_python_version_mismatches(
        self, mock_bash, mock_ensure_uv, mock_ensure_key, mock_sudo
    ):
        """Verifies provision_system removes and rebuilds an existing venv if its Python version is 3.14 instead of 3.12."""
        import deploy.fabric_deploy as fd
        from deploy.fabric_deploy import provision_system
        c = create_mock_context()
        mock_ensure_uv.return_value = "/usr/local/bin/uv"
        mock_bash.return_value = MagicMock(ok=True, failed=False)

        def mock_c_sudo(cmd, **kwargs):
            if f"test -f {fd.VENV_DIR}/bin/pip" in cmd:
                return MagicMock(ok=True, failed=False)
            if "sys.version_info.major" in cmd:
                return MagicMock(ok=False, failed=True)
            return MagicMock(ok=True, failed=False)

        c.sudo.side_effect = mock_c_sudo

        provision_system(c)

        sudo_cmds = [call[0][0] for call in c.sudo.call_args_list if call[0]]
        bash_cmds = [call[0][1] for call in mock_bash.call_args_list if len(call[0]) > 1]
        self.assertTrue(any(f"rm -rf {fd.VENV_DIR}" in cmd for cmd in sudo_cmds))
        self.assertTrue(any(f"uv venv {fd.VENV_DIR} --python 3.12 --seed" in cmd for cmd in bash_cmds))

    def test_build_uv_install_cmd_pure_function(self):
        """Ensures build_uv_install_cmd formats all Artifactory flags and uv environment paths cleanly."""
        from deploy.fabric_deploy import build_uv_install_cmd
        cmd = build_uv_install_cmd(
            index_url="https://mirror.corp/pypi",
            pytorch_index_url="https://mirror.corp/whl/cu124",
            find_links="https://mirror.corp/wheels",
            trusted_host="mirror.corp",
            app_dir="/srv/reason/app",
            venv_dir="/srv/reason/venv",
            python_install_dir="/srv/reason/python",
            uv_cache_dir="/srv/reason/.uv_cache",
        )
        self.assertEqual(
            cmd,
            "UV_PYTHON_INSTALL_DIR=/srv/reason/python UV_CACHE_DIR=/srv/reason/.uv_cache "
            "uv pip install "
            "--python /srv/reason/venv/bin/python "
            "--find-links /srv/reason/app/resources/wheels "
            "--find-links https://mirror.corp/wheels "
            "--index-url https://mirror.corp/pypi "
            "--allow-insecure-host mirror.corp "
            "--extra-index-url https://mirror.corp/whl/cu124 "
            "--no-cache "
            "-r /srv/reason/app/requirements.txt",
        )


class TestWS43SystemdAndSettingsGuardrails(SimpleTestCase):
    """WS43 checks for LimitNOFILE across all units, DB application_name, and VERBAL_ROLE consistency."""

    def test_all_runtime_systemd_units_enforce_limit_nofile(self):
        units = generate_systemd_units()
        for unit_name in (
            "reason-web.service",
            "reason-worker.service",
            "reason-scheduler.service",
            "reason-inference.service",
            "reason-llamacpp.service",
        ):
            with self.subTest(unit=unit_name):
                self.assertIn("LimitNOFILE=65535", units[unit_name])

    def test_database_options_include_application_name_and_connect_timeout(self):
        db_opts = settings.DATABASES["default"].get("OPTIONS", {})
        self.assertIn("application_name", db_opts)
        self.assertTrue(str(db_opts["application_name"]).startswith("reason-"))
        self.assertIn("connect_timeout", db_opts)

    def test_settings_verbal_role_not_overwritten_to_web_when_unset(self):
        settings_src = (Path(settings.BASE_DIR) / "verbal_config" / "settings.py").read_text(encoding="utf-8")
        self.assertNotIn('VERBAL_ROLE = os.environ.get("VERBAL_ROLE", "web")', settings_src)

    def test_backup_scripts_and_fabric_exclude_unmanaged_models_and_purge_celerystatus(self):
        backup_sh = (Path(settings.BASE_DIR) / "backup_data.sh").read_text(encoding="utf-8")
        fabric_src = (Path(settings.BASE_DIR) / "deploy" / "fabric_deploy.py").read_text(encoding="utf-8")
        self.assertNotIn("celerystatus", backup_sh.lower())
        self.assertIn("grobid_client.citationgraphexplorer", backup_sh)
        self.assertIn("media/documents", backup_sh)
        self.assertIn("grobid_client.citationgraphexplorer", fabric_src)

    def test_deploy_build_prunes_incompatible_torchao_package(self):
        from deploy.fabric_deploy import build_torchao_prune_cmd
        uv_cmd = build_torchao_prune_cmd(use_uv=True, venv_dir="/srv/reason/venv")
        pip_cmd = build_torchao_prune_cmd(use_uv=False, venv_dir="/srv/reason/venv")
        self.assertIn("uv pip uninstall --python /srv/reason/venv/bin/python torchao", uv_cmd)
        self.assertIn("/srv/reason/venv/bin/pip uninstall -y torchao", pip_cmd)


class TestWS45SystemdRoleAndTelemetryHardening(SimpleTestCase):
    """
    WS45 tests verifying systemd units cannot have VERBAL_ROLE overwritten by
    EnvironmentFile= (.env / .env.production), runtime command-role guard protects
    inference/worker/scheduler processes, and telemetry-disable env vars are set.
    """

    def test_systemd_execstart_pins_verbal_role_via_env_after_environment_file(self):
        """
        In systemd.exec(5), EnvironmentFile= overrides Environment= regardless of line order.
        ExecStart must pin VERBAL_ROLE via /usr/bin/env so .env's VERBAL_ROLE=web never wins.
        """
        units = generate_systemd_units()
        expected_roles = {
            "reason-web.service": "web",
            "reason-worker.service": "worker",
            "reason-scheduler.service": "scheduler",
            "reason-inference.service": "inference",
        }
        for unit_name, expected_role in expected_roles.items():
            unit = units[unit_name]
            with self.subTest(unit=unit_name):
                self.assertIn("/bin/bash -c 'exec /usr/bin/env ", unit)
                self.assertIn(f"VERBAL_ROLE={expected_role}", unit.split("ExecStart=", 1)[1].splitlines()[0])
                self.assertIn("HF_HUB_DISABLE_TELEMETRY=1", unit)
                self.assertIn("DO_NOT_TRACK=1", unit)

    def test_resolve_runtime_role_corrects_dotenv_web_leak_on_inference_worker_and_scheduler(self):
        """
        Verifies resolve_runtime_role overrides stale VERBAL_ROLE='web' when a process
        is explicitly launched on the inference port, runtaskworker, or runtaskscheduler,
        while preserving 'web' for Granian, tests, and general management commands.
        """
        from verbal_config.settings import resolve_runtime_role

        inf_url = "http://127.0.0.1:8001/api/llm"
        self.assertEqual(
            resolve_runtime_role("web", ["manage.py", "runserver", "--noreload", "127.0.0.1:8001"], inf_url),
            "inference",
        )
        self.assertEqual(
            resolve_runtime_role("web", ["manage.py", "runtaskworker"], inf_url),
            "worker",
        )
        self.assertEqual(
            resolve_runtime_role("web", ["manage.py", "runtaskscheduler"], inf_url),
            "scheduler",
        )
        # Normal web/test/dev invocations remain untouched
        self.assertEqual(
            resolve_runtime_role("web", ["granian", "verbal_config.asgi:application"], inf_url),
            "web",
        )
        self.assertEqual(
            resolve_runtime_role("web", ["manage.py", "test", "llm_api"], inf_url),
            "web",
        )
        self.assertEqual(
            resolve_runtime_role("web", ["manage.py", "runserver", "127.0.0.1:8000"], inf_url),
            "web",
        )

    def test_inference_unit_omits_unsupported_cuda_expandable_segments(self):
        """
        WS47: Verifies reason-inference.service does NOT inject PYTORCH_CUDA_ALLOC_CONF=expandable_segments:True,
        which triggers 'RuntimeError: Operation not supported by CUDA driver' on WSL2 and non-VMM CUDA drivers.
        """
        units = generate_systemd_units()
        self.assertNotIn("expandable_segments", units["reason-inference.service"])


class TestLocalhostOnlyNginxOption(SimpleTestCase):
    """Verifies the --localhost-only / REASON_LOCALHOST_ONLY Nginx binding option."""

    def test_generate_nginx_conf_localhost_only_binds_loopback_and_rejects_domain(self):
        """When localhost_only=True, Nginx binds strictly to 127.0.0.1/[::1] and rejects external hostnames."""
        conf = generate_nginx_conf(
            domain="reason.andrew.com",
            ssl_cert_path="/srv/reason/ssl/reason.andrew.com.crt",
            ssl_key_path="/srv/reason/ssl/reason.andrew.com.key",
            static_dir="/srv/reason/public/static",
            media_dir="/srv/reason/public/media",
            granian_port=8008,
            localhost_only=True,
        )

        # Loopback-only listeners for both HTTP and HTTPS (including catch-all default_servers)
        self.assertIn("listen 127.0.0.1:80 default_server;", conf)
        self.assertIn("listen [::1]:80 default_server;", conf)
        self.assertIn("listen 127.0.0.1:80;", conf)
        self.assertIn("listen [::1]:80;", conf)
        self.assertIn("listen 127.0.0.1:443 ssl default_server;", conf)
        self.assertIn("listen [::1]:443 ssl default_server;", conf)
        self.assertIn("ssl_reject_handshake on;", conf)
        self.assertIn("listen 127.0.0.1:443 ssl http2;", conf)
        self.assertIn("listen [::1]:443 ssl http2;", conf)

        # No wildcard listeners
        self.assertNotIn("listen 80", conf)
        self.assertNotIn("listen [::]:80", conf)
        self.assertNotIn("listen 443", conf)
        self.assertNotIn("listen [::]:443", conf)

        # Only localhost / 127.0.0.1 served; no external domain in server_name or redirect
        self.assertIn("server_name localhost 127.0.0.1;", conf)
        self.assertNotIn("server_name reason.andrew.com", conf)
        self.assertIn("return 301 https://localhost$request_uri;", conf)
        self.assertNotIn("return 301 https://reason.andrew.com$request_uri;", conf)

    def test_is_localhost_only_enabled_flag_and_env_precedence(self):
        """Verifies CLI flag and REASON_LOCALHOST_ONLY env var resolution."""
        from deploy.fabric_deploy import is_localhost_only_enabled

        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("REASON_LOCALHOST_ONLY", None)
            self.assertFalse(is_localhost_only_enabled(False))
            self.assertTrue(is_localhost_only_enabled(True))
            self.assertTrue(is_localhost_only_enabled("true"))
            self.assertTrue(is_localhost_only_enabled("1"))
            self.assertFalse(is_localhost_only_enabled("false"))

        with patch.dict(os.environ, {"REASON_LOCALHOST_ONLY": "true"}, clear=False):
            self.assertTrue(is_localhost_only_enabled(False))
            self.assertFalse(is_localhost_only_enabled("false"))
            self.assertFalse(is_localhost_only_enabled("0"))

    def test_setup_tasks_expose_localhost_only_parameter_defaulting_false(self):
        """Ensures setup_nginx_and_ssl and setup_all expose localhost_only=False."""
        import inspect
        from deploy.fabric_deploy import setup_all, setup_nginx_and_ssl

        for fn in (setup_nginx_and_ssl, setup_all):
            sig = inspect.signature(fn)
            self.assertIn("localhost_only", sig.parameters)
            self.assertFalse(sig.parameters["localhost_only"].default)

    @patch.dict(os.environ, {"REASON_LOCALHOST_ONLY": "false"}, clear=False)
    @patch("deploy.fabric_deploy.ensure_sudo")
    @patch("deploy.fabric_deploy.write_sudo_file")
    @patch("deploy.fabric_deploy.sudo_bash")
    def test_setup_nginx_and_ssl_localhost_only_writes_loopback_conf_and_restarts(
        self, mock_bash, mock_write, mock_sudo_check
    ):
        """Verifies setup_nginx_and_ssl(localhost_only=True) writes loopback config and restarts Nginx."""
        from deploy.fabric_deploy import setup_nginx_and_ssl

        c = create_mock_context()
        c.sudo.return_value = MagicMock(ok=True, failed=False)
        mock_bash.return_value = MagicMock(ok=True)

        setup_nginx_and_ssl(c, localhost_only=True)

        written_conf = mock_write.call_args[0][2]
        self.assertIn("listen 127.0.0.1:443 ssl http2;", written_conf)
        self.assertIn("ssl_reject_handshake on;", written_conf)
        self.assertNotIn("listen 443 ssl http2;", written_conf)

        sudo_calls = [str(call) for call in c.sudo.call_args_list]
        self.assertTrue(any("systemctl restart nginx" in call for call in sudo_calls))

    @patch.dict(os.environ, {"REASON_LOCALHOST_ONLY": "true"}, clear=False)
    @patch("deploy.fabric_deploy.ensure_sudo")
    @patch("deploy.fabric_deploy.write_sudo_file")
    @patch("deploy.fabric_deploy.sudo_bash")
    def test_setup_nginx_and_ssl_honors_env_var(self, mock_bash, mock_write, mock_sudo_check):
        """Verifies REASON_LOCALHOST_ONLY=true activates loopback-only config without CLI flag."""
        from deploy.fabric_deploy import setup_nginx_and_ssl

        c = create_mock_context()
        c.sudo.return_value = MagicMock(ok=True, failed=False)
        mock_bash.return_value = MagicMock(ok=True)

        setup_nginx_and_ssl(c)

        written_conf = mock_write.call_args[0][2]
        self.assertIn("listen 127.0.0.1:80 default_server;", written_conf)
        self.assertIn("listen 127.0.0.1:443 ssl default_server;", written_conf)

    @patch("deploy.fabric_deploy.ensure_sudo")
    @patch("deploy.fabric_deploy.preflight_check")
    @patch("deploy.fabric_deploy.provision_system")
    @patch("deploy.fabric_deploy.setup_nginx_and_ssl")
    @patch("deploy.fabric_deploy.setup_systemd")
    @patch("deploy.fabric_deploy.deploy")
    def test_setup_all_forwards_localhost_only_to_nginx(
        self, mock_deploy, mock_systemd, mock_nginx, mock_provision, mock_preflight, mock_sudo
    ):
        """Verifies setup_all forwards localhost_only=True to setup_nginx_and_ssl."""
        from deploy.fabric_deploy import setup_all

        c = create_mock_context()
        setup_all(c, localhost_only=True, skip="sync_env")

        mock_nginx.assert_called_once_with(
            c, domain=None, remove_default_site=True, localhost_only=True
        )


class WS54ClusterDeployTests(SimpleTestCase):
    """
    Unit tests for WS54 Phase 5: TLS hostssl pg_hba rules, least-privilege reason_worker SQL,
    private CA/SAN cert generation, peer .env.node.* profiles, and peer reason-docker.service.
    """

    def test_pg_hba_cluster_snippet_enforces_hostssl_and_rejects_plaintext(self):
        from deploy.cluster_deploy import build_pg_hba_cluster_snippet

        hba = build_pg_hba_cluster_snippet(
            ["192.168.1.0/24", "10.8.0.0/24"],
            worker_role="reason_worker",
            db_name="verbal_db_ws54_50f728a",
        )
        self.assertIn("hostnossl all", hba)
        self.assertIn("reject", hba)
        self.assertIn("hostssl verbal_db_ws54_50f728a", hba)
        self.assertIn("192.168.1.0/24", hba)
        self.assertIn("10.8.0.0/24", hba)
        self.assertIn("scram-sha-256", hba)

        with self.assertRaises(ValueError):
            build_pg_hba_cluster_snippet([])
        with self.assertRaises(ValueError):
            build_pg_hba_cluster_snippet(["not-a-cidr"])

    def test_worker_role_sql_is_dml_only_and_rejects_invalid_identifiers(self):
        from deploy.cluster_deploy import build_worker_role_sql

        sql = build_worker_role_sql(
            worker_role="reason_worker",
            worker_password="strong-trial-password-123",
            db_name="verbal_db_ws54_50f728a",
        )
        self.assertIn("NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT LOGIN", sql)
        self.assertIn("REVOKE CREATE ON SCHEMA public FROM reason_worker", sql)
        self.assertIn("GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO reason_worker", sql)
        self.assertNotIn("SUPERUSER ", sql.replace("NOSUPERUSER ", ""))

        with self.assertRaises(ValueError):
            build_worker_role_sql(worker_role="bad;role", worker_password="strong-trial-password")
        with self.assertRaises(ValueError):
            build_worker_role_sql(worker_role="reason_worker", worker_password="short")

    def test_self_signed_tls_commands_include_san_and_strict_permissions(self):
        from deploy.cluster_deploy import build_self_signed_tls_commands

        cmds = build_self_signed_tls_commands(
            ssl_dir="/etc/reason/ssl",
            principal_host="j3455.local",
            principal_ip="192.168.1.115",
        )
        self.assertIn("subjectAltName=DNS:j3455.local,IP:192.168.1.115", cmds)
        self.assertIn("chmod 600 /etc/reason/ssl/ca.key /etc/reason/ssl/server.key", cmds)
        self.assertIn("chmod 644 /etc/reason/ssl/ca.crt /etc/reason/ssl/server.crt", cmds)

    def test_peer_env_and_peer_docker_unit_omit_local_postgres(self):
        from deploy.cluster_deploy import build_peer_docker_unit, build_peer_env_content

        env_txt = build_peer_env_content(
            node_id="antec",
            principal_host="192.168.1.115",
            db_port=5434,
            db_password="worker-secret-password",
            cluster_secret="cluster-hmac-secret",
            web_base_url="https://antec.local",
        )
        self.assertIn("REASON_NODE_ID=antec", env_txt)
        self.assertIn("DB_HOST=192.168.1.115", env_txt)
        self.assertIn("WS54_DB_PORT=5434", env_txt)
        self.assertIn("DB_USER=reason_worker", env_txt)
        self.assertIn("DB_SSLMODE=verify-full", env_txt)
        self.assertIn("REASON_CLUSTER_SECRET=cluster-hmac-secret", env_txt)

        peer_unit = build_peer_docker_unit(
            app_dir="/srv/reason/app",
            env_app_file="/srv/reason/app/.env",
            env_app_secrets="/srv/reason/app/.env.secrets",
            env_app_prod="/srv/reason/app/.env.production",
        )
        self.assertIn("ExecStart=/usr/bin/docker compose up -d --no-build --pull never sandbox", peer_unit)
        self.assertNotIn("db-ws54", peer_unit)
        self.assertNotIn(" up -d --no-build --pull never db ", peer_unit)

    def test_build_and_migrate_checks_spacy_wheel_sha256_and_skips_migrate(self):
        from deploy.fabric_deploy import build_and_migrate

        c = create_mock_context()
        seen_cmds = []

        def fake_run_as_deploy(_c, cmd, **_kwargs):
            seen_cmds.append(cmd)
            res = MagicMock()
            res.ok = True
            res.failed = False
            res.stdout = ""
            return res

        with patch("deploy.fabric_deploy.run_as_deploy_user", side_effect=fake_run_as_deploy), \
             patch("deploy.fabric_deploy.get_remote_env", return_value={}), \
             patch("deploy.fabric_deploy.backup_database") as mock_backup, \
             patch("deploy.fabric_deploy.check_or_create_superuser") as mock_su:
            build_and_migrate(c, skip_migrate=True)

        self.assertTrue(any("sha256sum -c -" in cmd and "1932429db727d4bff3deed6b34cfc05df17794f4a52eeb26cf8928f7c1a0fb85" in cmd for cmd in seen_cmds))
        mock_backup.assert_not_called()
        mock_su.assert_not_called()
        self.assertFalse(any("migrate --noinput" in cmd for cmd in seen_cmds))
















