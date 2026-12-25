"""Exercise the extracted delivery with Docker Compose, without starting a daemon."""

import hashlib
import json
import os
import runpy
import subprocess
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

TOOLS = Path(__file__).resolve().parent


def overlay(template, values):
    lines = []
    for line in template.splitlines():
        key = line.partition("=")[0]
        lines.append(f"{key}={values[key]}" if key in values else line)
    return "\n".join(lines) + "\n"


class MultihostPackageTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        archive = self.root / "deployment.tgz"
        subprocess.run([sys.executable, TOOLS / "package_multihost.py", archive], check=True)
        with tarfile.open(archive) as contents:
            contents.extractall(self.root, filter="data")
        self.package = self.root / "moss-server-multihost"
        self.environment = {
            key: value
            for key, value in os.environ.items()
            if not key.startswith(("DOCKER_", "COMPOSE_", "MOSSWORK_")) and key != "IM_APP_PASSWORD"
        }

    def invoke(self, *arguments, check=True):
        return subprocess.run(
            [sys.executable, self.package / "multihost.py", *arguments],
            env=self.environment,
            capture_output=True,
            text=True,
            check=check,
        )

    def settings(self, name, text):
        path = self.root / name
        path.write_text(text)
        path.chmod(0o600)
        return path

    def render(self, role, env_file):
        self.invoke("config", role, env_file)
        result = subprocess.check_output(
            [
                "docker",
                "--host",
                "unix:///var/run/docker.sock",
                "compose",
                "--env-file",
                env_file,
                "-f",
                self.package / f"compose.{role}-host.yml",
                "--profile",
                "bootstrap",
                "config",
                "--format",
                "json",
            ],
            env=self.environment,
        )
        return json.loads(result)

    def test_engine_preflight_rejects_missing_swap_and_old_image(self):
        check = runpy.run_path(str(self.package / "multihost.py"))["check_engine"]
        info = {
            "OSType": "linux",
            "Architecture": "x86_64",
            "MemoryLimit": True,
            "SwapLimit": False,
        }
        digest = "a" * 64
        services = {
            "worker": {
                "image": "moss-server:fixture",
                "labels": {"org.mosswork.expected-source": digest},
            }
        }
        with patch("subprocess.check_output", return_value=json.dumps(info)) as docker:
            with self.assertRaisesRegex(ValueError, "SwapLimit"):
                check("worker", services)
            docker.assert_called_once()
        info["SwapLimit"] = True
        image = [
            {
                "Id": "sha256:fixture",
                "Os": "linux",
                "Architecture": "amd64",
                "Config": {"Labels": {}},
            }
        ]
        with (
            patch("subprocess.check_output", side_effect=[json.dumps(info), json.dumps(image)]),
            self.assertRaisesRegex(ValueError, "source digest"),
        ):
            check("worker", services)
        image[0]["Config"]["Labels"]["org.mosswork.source-archive-sha256"] = digest
        replies = [json.dumps(info), json.dumps(image), "--role [monolith|init|web|worker]"]
        with patch("subprocess.check_output", side_effect=replies) as docker:
            with self.assertRaisesRegex(ValueError, "role control"):
                check("worker", services)
            command = docker.call_args.args[0]
            self.assertEqual(command[command.index("--pull") + 1], "never")
            self.assertEqual(command[command.index("--network") + 1], "none")

    def test_arm_control_uses_amd64_image_smoke(self):
        check = runpy.run_path(str(self.package / "multihost.py"))["check_engine"]
        info = json.dumps({"OSType": "linux", "Architecture": "aarch64"})
        digest = "a" * 64
        image = json.dumps(
            [
                {
                    "Id": "sha256:test",
                    "Os": "linux",
                    "Architecture": "amd64",
                    "Config": {"Labels": {"org.mosswork.source-archive-sha256": digest}},
                }
            ]
        )
        services = {
            "control": {"image": "app", "labels": {"org.mosswork.expected-source": digest}},
            "communication": {"image": "im"},
        }
        with patch(
            "subprocess.check_output",
            side_effect=[info, image, image, "--role [control|worker|web]"],
        ) as docker:
            check("control", services)
            command = docker.call_args.args[0]
            self.assertEqual(command[command.index("--platform") + 1], "linux/amd64")

    def test_manifest_and_credentials(self):
        entries = (self.package / "SHA256SUMS").read_text().splitlines()
        manifest = {name: checksum for checksum, name in (entry.split("  ") for entry in entries)}
        self.assertEqual(
            set(manifest),
            {
                file.relative_to(self.package).as_posix()
                for file in self.package.rglob("*")
                if file.is_file()
            }
            - {"SHA256SUMS"},
        )
        for name, source in {
            "multihost-nginx.conf.example": TOOLS.parent
            / "docker/enterprise/multihost-nginx.conf.example",
            "WORKER-ALERTS.md": TOOLS.parent / "docker/enterprise/WORKER-ALERTS.md",
            "verify_workspace_restore.py": TOOLS.parent
            / "docker/enterprise/verify_workspace_restore.py",
            "docs/design/workspace-recovery-certificates.md": TOOLS.parent
            / "docs/design/workspace-recovery-certificates.md",
        }.items():
            self.assertEqual(manifest[name], hashlib.sha256(source.read_bytes()).hexdigest())
        for name, digest in manifest.items():
            self.assertEqual(hashlib.sha256((self.package / name).read_bytes()).hexdigest(), digest)
        subprocess.run(
            [sys.executable, "-IB", "verify_workspace_restore.py", "--help"],
            cwd=self.package,
            check=True,
            capture_output=True,
        )
        directory = self.root / "keys"
        nodes = ["runtime-worker", "runtime-worker2"]
        self.assertNotEqual(
            self.invoke("credentials", directory, nodes[0], nodes[0], check=False).returncode, 0
        )
        self.assertFalse(directory.exists())
        result = self.invoke("credentials", directory, *nodes)
        private = directory / "runtime-grant-private.pem"
        public = directory / "runtime-grant-public.pem"
        self.assertEqual(private.stat().st_mode & 0o777, 0o600)
        public_der = subprocess.check_output(
            ["openssl", "pkey", "-pubin", "-in", public, "-outform", "DER", "-pubout"]
        )
        self.assertEqual(
            public_der,
            subprocess.check_output(
                ["openssl", "pkey", "-in", private, "-outform", "DER", "-pubout"]
            ),
        )
        self.assertEqual(public_der[:12], bytes.fromhex("302a300506032b6570032100"))
        registry = json.loads((directory / "node-registry.json").read_bytes())
        self.assertEqual(set(registry), set(nodes))
        self.assertEqual(len(set(registry.values())), len(nodes))
        for node in nodes:
            path = directory / f"{node}.token"
            token = path.read_bytes().strip()
            self.assertRegex(token.decode(), r"^[A-Za-z0-9_-]{32,256}$")
            self.assertEqual(hashlib.sha256(token).hexdigest(), registry[node])
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            self.assertNotIn(token.decode(), result.stdout + result.stderr)
        self.assertNotEqual(
            self.invoke("credentials", directory, *nodes, check=False).returncode, 0
        )
        self.assertEqual(json.loads((directory / "node-registry.json").read_bytes()), registry)

    def test_extracted_cluster(self):
        examples = self.package / "multihost-control.env.example"
        worker_example = (self.package / "multihost-worker.env.example").read_text()
        data = self.root / "data"
        base = self.root / "base.env"
        subprocess.run(
            ["bash", self.package / "prepare.sh", "--data", data, "--env", base],
            check=True,
            capture_output=True,
            env=self.environment,
        )
        for profile, count in [("8g", 2), ("16g", 3)]:
            with self.subTest(profile=profile):
                topology = {}
                for index in range(1, count + 1):
                    node = "runtime-worker" + (str(index) if index > 1 else "")
                    address = f"192.0.2.{10 + index}"
                    topology[node] = f"http://{address}:8088"
                    worker_env = self.settings(
                        node,
                        overlay(
                            worker_example,
                            {
                                "MOSSWORK_NODE_ID": node,
                                "MOSSWORK_SOURCE_SHA256": "a" * 64,
                                "MOSSWORK_NODE_BIND_IP": address,
                                "MOSSWORK_RESOURCE_PROFILE": profile,
                                "MOSSWORK_APP_IMAGE": "moss-server:fixture",
                                "MOSSWORK_DATABASE_URL": "postgresql://mosswork_app:fixture@192.0.2.10/mosswork",
                                "MOSSWORK_WORKER_BOOT": f"fixture-{node}",
                                "MOSSWORK_DOCKER_GID": "1000",
                            },
                        ),
                    )
                    model = self.render("worker", worker_env)
                    self.assertEqual(set(model["services"]), {"worker"})
                    worker = model["services"]["worker"]
                    env = worker["environment"]
                    self.assertEqual(worker["image"], env["MOSSWORK_SANDBOX_IMAGE"])
                    self.assertEqual(worker["labels"]["org.mosswork.node"], node)
                    self.assertEqual(env["MOSSWORK_NODE_ID"], node)
                    self.assertEqual(
                        worker["labels"]["org.mosswork.incarnation"],
                        env["MOSSWORK_NODE_INCARNATION"],
                    )
                    self.assertEqual(worker["ports"][0]["host_ip"], address)
                    self.assertEqual(worker["restart"], "no")
                    self.assertIn(
                        "/var/run/docker.sock", {item["target"] for item in worker["volumes"]}
                    )
                    self.assertEqual(
                        set(model["secrets"]),
                        {"node_token", "control_ca", "im_identity", "runtime_grant_public"},
                    )
                    for name in (
                        "MOSSWORK_NODE_TOKEN_FILE",
                        "MOSSWORK_CONTROL_CA_FILE",
                        "MOSSWORK_RUNTIME_GRANT_PUBLIC_KEY_FILE",
                    ):
                        self.assertIn(
                            env[name].split("/")[-1],
                            {entry["source"] for entry in worker["secrets"]},
                        )
                    self.assertEqual(env["MOSSWORK_RESOURCE_PROFILE"], profile)
                    self.assertEqual(env["MOSSWORK_NODE_CAPACITY"], "30")
                    self.assertEqual(env["MOSSWORK_NODE_SANDBOX_SLOTS"], "30")
                    self.assertEqual(worker["pull_policy"], "never")
                    self.assertNotIn("build", worker)
                control_env = self.settings(
                    "control.env",
                    overlay(
                        base.read_text() + examples.read_text(),
                        {
                            "MOSSWORK_APP_IMAGE": "moss-server:fixture",
                            "MOSSWORK_SOURCE_SHA256": "a" * 64,
                            "MOSSWORK_RESOURCE_PROFILE": profile,
                            "MOSSWORK_REMOTE_WORKER_URLS": f"'{json.dumps(topology)}'",
                        },
                    ),
                )
                services = self.render("control", control_env)["services"]
                self.assertEqual(
                    set(services), {"postgres", "initialize", "communication", "control", "web"}
                )
                for item in services.values():
                    self.assertNotIn("build", item)
                    self.assertEqual(item["pull_policy"], "never")
                    self.assertNotIn(
                        "/var/run/docker.sock",
                        {mount["target"] for mount in item.get("volumes", [])},
                    )
                self.assertEqual(
                    json.loads(services["initialize"]["environment"]["MOSSWORK_WORKER_URLS"]),
                    topology,
                )
                for role in ("initialize", "control", "web"):
                    self.assertEqual(services[role]["image"], "moss-server:fixture")
                    self.assertEqual(
                        services[role]["environment"]["MOSSWORK_RESOURCE_PROFILE"], profile
                    )
                    self.assertEqual(
                        services[role]["command"][3], "init" if role == "initialize" else role
                    )
                self.assertEqual(
                    services["web"]["environment"]["MOSSWORK_CONTROL_URL"],
                    services["initialize"]["environment"]["MOSSWORK_CONTROL_URL"],
                )
                self.assertEqual(services["control"]["ports"][0]["host_ip"], "127.0.0.1")
                for name, service in services.items():
                    mounted = {item["source"] for item in service.get("secrets", [])}
                    self.assertEqual("runtime_grant_private" in mounted, name == "control")
                self.assertEqual(
                    services["control"]["environment"]["MOSSWORK_RUNTIME_GRANT_PRIVATE_KEY_FILE"],
                    "/run/secrets/runtime_grant_private",
                )
                self.assertEqual(
                    services["web"]["depends_on"]["control"]["condition"], "service_healthy"
                )
                self.assertEqual(
                    services["control"]["environment"]["MOSSWORK_NODE_REGISTRY_FILE"],
                    "/run/secrets/node_registry",
                )
                self.assertTrue(
                    (self.package / "init-databases.sh").samefile(
                        next(
                            mount["source"]
                            for mount in services["postgres"]["volumes"]
                            if "initdb" in mount["target"]
                        )
                    )
                )
        worker_env.write_text(worker_env.read_text().replace("https://control.", "http://control."))
        self.assertIn("HTTPS", self.invoke("config", "worker", worker_env, check=False).stderr)
        control_env.write_text(
            control_env.read_text().replace(
                "PRIMARY_WORKER_URL=http://192.0.2.11", "PRIMARY_WORKER_URL=http://192.0.2.12"
            )
        )
        self.assertIn(
            "primary URL", self.invoke("config", "control", control_env, check=False).stderr
        )


if __name__ == "__main__":
    unittest.main()
