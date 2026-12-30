"""Regression checks for preflight orchestration, without downloads or browsers."""

import json
import os
import socket
import socketserver
import threading
import time

from check_results import (
    Result,
    judge,
    parse_expectations,
    read_allure,
    read_artillery,
    read_gradle,
    read_jest,
)
from preflight_history import recent_runs, render
from pathlib import Path
import subprocess
import tempfile
import unittest


class PreflightTest(unittest.TestCase):
    def shell(self, body, *args, shell="/bin/bash"):
        script = Path(__file__).with_name("check_all_demos.sh").resolve()
        return subprocess.run([
            shell, "-c", 'preflight_script="$1"; shift; source "$preflight_script"; ' + body,
            "test-preflight", str(script), *map(str, args),
        ], capture_output=True, text=True, timeout=30)

    def write_cli(self, directory, name, version):
        cli = Path(directory) / name
        cli.write_text(f"#!/bin/sh\necho {version}\n")
        cli.chmod(0o755)

    def pinned_cli_versions(self):
        text = Path(__file__).with_name("check_all_demos.sh").read_text()
        artillery = text.split("artillery@", 1)[1].split()[0]
        mockoon = text.split("@mockoon/cli@", 1)[1].split(";", 1)[0].split()[0]
        return artillery, mockoon

    def test_terminal_artillery_rejects_older_caller_cli_versions(self):
        artillery_pin, mockoon_pin = self.pinned_cli_versions()
        cases = (
            ("0.0.1", mockoon_pin, "artillery on the caller's PATH is not the pinned"),
            (artillery_pin, "0.0.1", "mockoon-cli on the caller's PATH is not the pinned"),
        )
        for artillery_version, mockoon_version, expected in cases:
            with tempfile.TemporaryDirectory() as directory:
                self.write_cli(directory, "artillery", artillery_version)
                self.write_cli(directory, "mockoon-cli", mockoon_version)
                result = self.shell(f'''
original_path={directory!r}
check_terminal_artillery
''')
                self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIn(expected, result.stderr)

    def test_terminal_artillery_accepts_pinned_caller_cli_versions(self):
        artillery_pin, mockoon_pin = self.pinned_cli_versions()
        with tempfile.TemporaryDirectory() as directory:
            self.write_cli(directory, "artillery", artillery_pin)
            self.write_cli(directory, "mockoon-cli", mockoon_pin)
            result = self.shell(f'''
original_path={directory!r}
check_terminal_artillery
''')
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_artillery_waits_for_its_own_backend_to_start(self):
        # Another server answers while this backend is still failing to bind.
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            result = self.shell(f'''
repo_root={str(root)!r}
temp_root={str(root)!r}
diagnostic_root={str(root)!r}
backend_port_in_use() {{ return 1; }}
curl() {{ return 0; }}
artillery() {{ touch {str(root / "artillery-ran")!r}; }}
mockoon-cli() {{ sleep 2; echo "Port 3000 is already in use" >&2; return 2; }}
run_artillery
''')
            self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertFalse((root / "artillery-ran").exists())

    def test_artillery_does_not_load_an_occupied_backend_port(self):
        posts = b'[{"id":1}]'

        class Handler(socketserver.BaseRequestHandler):
            def handle(self):
                self.request.recv(1024)
                self.request.sendall(
                    b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
                    b"Content-Length: " + str(len(posts)).encode() + b"\r\n\r\n" + posts
                )

        class Server(socketserver.TCPServer):
            # Let a second run bind while the last connections are still closing.
            allow_reuse_address = True

        server = Server(("127.0.0.1", 3000), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                result = self.shell(f'''
repo_root={str(root)!r}
temp_root={str(root)!r}
diagnostic_root={str(root)!r}
artillery() {{ touch {str(root / "artillery-ran")!r}; }}
mockoon-cli() {{ touch {str(root / "mockoon-ran")!r}; }}
run_artillery
''')
                self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIn("port 3000 is already in use", result.stderr)
                self.assertFalse((root / "artillery-ran").exists())
                self.assertFalse((root / "mockoon-ran").exists())
                with socket.create_connection(("127.0.0.1", 3000), timeout=2) as client:
                    client.sendall(b"GET /posts HTTP/1.1\r\nHost: localhost\r\n\r\n")
                    self.assertIn(b"200 OK", client.recv(1024))
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)

    def test_artillery_rejects_one_missing_route_among_successful_responses(self):
        counters = {"http.requests": 3, "http.codes.200": 2, "http.codes.404": 1}
        with tempfile.TemporaryDirectory() as directory:
            report = Path(directory) / "results.json"
            report.write_text(json.dumps({"aggregate": {"counters": counters}}))
            failures = [result for result in read_artillery(report) if result.status == "failed"]
            self.assertEqual(len(failures), 1)

    def test_cached_sdkman_temurin_returns_every_match_newest_first(self):
        with tempfile.TemporaryDirectory() as directory:
            java = Path(directory) / "candidates" / "java"
            for name in ("25.0.1-tem", "25.0.2-tem", "25.0.2.1-tem", "25.0.10-tem", "21.0.9-tem"):
                (java / name).mkdir(parents=True)
            result = self.shell(f"cached_sdkman_temurin {str(directory)!r} 25")
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(
                result.stdout.splitlines(),
                ["25.0.10-tem", "25.0.2.1-tem", "25.0.2-tem", "25.0.1-tem"],
            )
            missing = self.shell(f"cached_sdkman_temurin {str(directory)!r} 17")
            self.assertEqual(missing.returncode, 1)
            self.assertEqual(missing.stdout, "")

    def test_gradle_launcher_failure_cannot_reuse_results(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            demo = root / "junit-awaitility"
            results = demo / "build/test-results/test"
            results.mkdir(parents=True)
            (results / "TEST-demo.xml").write_text(
                '<testsuite><testcase classname="demo" name="passes"/></testsuite>')
            launcher = demo / "gradlew"
            launcher.write_text("#!/bin/sh\necho 'wrapper unavailable' >&2\nexit 1\n")
            launcher.chmod(0o755)
            # Source with no arguments, since the preflight parses its CLI on load.
            result = self.shell(f'''
repo_root={str(root)!r}
java() {{ :; }}
run_java_demo junit-awaitility
''')
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("no test results were found", result.stdout)
            self.assertFalse(list(results.glob("*.xml")))

    def test_online_success_requires_offline_success(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            subprocess.run(["git", "init", "-q", str(root)], check=True)
            result = self.shell(f'''
repo_root={str(root)!r}
allow_codex_prompt=false
is_online() {{ return 0; }}
for function in bootstrap_nvm bootstrap_sdkman bootstrap_mise bootstrap_pnpm \\
    check_root_layout check_runtimes prepare_docker prepare_docker_images \\
    prepare_node_dependencies prepare_artillery_tools check_terminal_artillery \\
    run_java_demo run_jest_demo run_webdriverio \\
    run_artillery run_pumba check_worktree check_terminal_report; do
    eval "$function() {{ return 0; }}"
done
run_offline_verification() {{ echo 'simulated offline failure'; return 1; }}
main
''')
            self.assertNotEqual(result.returncode, 0, result.stdout)
            self.assertIn("Offline readiness: offline verification failed", result.stdout)
            statuses = list((root / ".git/testing-toolbox-preflight").glob("*/status.txt"))
            self.assertEqual([p.read_text().strip() for p in statuses], ["failed"])

    def test_preflight_rejects_broken_terminal_report_command(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            subprocess.run(["git", "init", "-q", str(root)], check=True)
            result = self.shell(f'''
repo_root={str(root)!r}
allow_codex_prompt=false
is_online() {{ return 1; }}
for function in bootstrap_nvm bootstrap_sdkman bootstrap_mise bootstrap_pnpm \\
    check_root_layout check_runtimes prepare_docker prepare_docker_images \\
    prepare_node_dependencies prepare_artillery_tools check_terminal_artillery \\
    run_java_demo run_jest_demo run_webdriverio \\
    run_artillery run_pumba check_worktree; do
    eval "$function() {{ return 0; }}"
done
check_terminal_report() {{ reason 'caller pnpm ENOEXEC'; }}
main
''')
            self.assertNotEqual(result.returncode, 0, result.stdout)
            self.assertIn("Terminal report command: caller pnpm ENOEXEC", result.stdout)

    def test_report_probe_uses_callers_launcher(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "webdriverio").mkdir()
            for name, output in [("caller", "caller ENOEXEC"), ("bootstrap", "wrong launcher")]:
                folder = root / name
                folder.mkdir()
                cli = folder / "pnpm"
                cli.write_text(f"#!/bin/sh\necho '{output}' >&2\nexit 126\n")
                cli.chmod(0o755)
            result = self.shell(f'''
repo_root={str(root)!r}
temp_root="$repo_root"
diagnostic_root="$repo_root"
prepared_report_dir="$repo_root/webdriverio/allure-report"
original_path="$repo_root/caller:$PATH"
export PATH="$repo_root/bootstrap:$PATH"
check_terminal_report
''')
            self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn("caller ENOEXEC", result.stderr)
            self.assertNotIn("wrong launcher", result.stderr)
            self.assertIn("pnpm run report failed in the caller's environment", result.stderr)

    def test_terminal_artillery_keeps_failure_reason_and_caller_path(self):
        result = self.shell('''
export PATH="/tmp/caller-artillery-path:$PATH"
caller_path="$PATH"
original_path=/nonexistent
failed=()
passed=()
record "Terminal Artillery commands" check_terminal_artillery
[[ "$PATH" == "$caller_path" ]] || { printf 'PATH changed to %s\\n' "$PATH" >&2; exit 2; }
printf '%s\\n' "${failed[@]}"
''')
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn(
            "Terminal Artillery commands: artillery or mockoon-cli is unavailable on the caller's PATH; run pnpm setup and reopen the terminal",
            result.stdout,
        )

    def test_reconnect_preserves_original_offline_mode(self):
        result = self.shell('''
offline=true
internet_is_reachable() { return 0; }
wait_for_reconnect
[[ "$offline" == true ]]
''')
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_no_codex_overrides_automatic_repair(self):
        script = Path(__file__).with_name("check_all_demos.sh").resolve()
        result = subprocess.run([
            "bash", "-c", 'source "$1" --fix-with-codex --no-codex; '
            '[[ "$fix_with_codex" == false && "$allow_codex_prompt" == false ]]',
            "test-preflight", str(script),
        ], capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_repair_exit_zero_does_not_override_failed_verification(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            codex = root / "codex"
            codex.write_text('#!/bin/sh\nprintf "%s\\n" "$@"\necho "repair-mode=${TESTING_TOOLBOX_OFFLINE-unset}"\ncat >/dev/null\nexit 0\n')
            codex.chmod(0o755)
            rerun = root / "rerun"
            rerun.write_text('#!/bin/sh\necho "verification $*"\nexit 1\n')
            rerun.chmod(0o755)
            result = self.shell(f'''
export TESTING_TOOLBOX_OFFLINE=true
diagnostic_root={str(root)!r}
codex_log="$diagnostic_root/codex-repair.log"
script_path="$diagnostic_root/rerun"
find_codex() {{ printf '%s\\n' "$diagnostic_root/codex"; }}
write_codex_prompt() {{ echo test >"$1"; }}
offer_codex_fix true
''')
            self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
            self.assertIn("--yolo", result.stdout)
            self.assertIn("repair-mode=unset", result.stdout)
            self.assertIn("verification --no-codex", result.stdout)

    def test_offline_selects_installed_pnpm_before_old_path_entry(self):
        script = Path(__file__).with_name("check_all_demos.sh").resolve()
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for name, version in [("old", "10.25.0"), ("node", "12.13.0")]:
                folder = root / name
                folder.mkdir()
                cli = folder / "pnpm"
                cli.write_text(f"#!/bin/sh\necho {version}\n")
                cli.chmod(0o755)
            (root / "prefix").mkdir()
            (root / "prefix/bin").symlink_to(root / "node", target_is_directory=True)
            result = subprocess.run([
                "bash", "-c", '''
preflight_script="$1"
fixture="$2"
set --
source "$preflight_script"
offline=true
export PATH="$fixture/old:$fixture/node:$PATH"
node() { printf '12.13.0\\n'; }
npm() { printf '%s\\n' "$fixture/prefix"; }
# Mimic npm's actual global prefix layout.
bootstrap_pnpm
[[ ${#setup_problems[@]} -eq 0 ]] && [[ "$(pnpm --version)" == 12.13.0 ]]
''', "test-preflight", str(script), str(root),
            ], capture_output=True, text=True, timeout=30)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_bootstrap_pnpm_finds_linux_pnpm_home_bin(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            pnpm_home = root / "pnpm-home"
            (pnpm_home / "bin").mkdir(parents=True)
            cli = pnpm_home / "bin" / "pnpm"
            cli.write_text("#!/bin/sh\necho 12.30.1\n")
            cli.chmod(0o755)
            old = root / "old"
            old.mkdir()
            old_cli = old / "pnpm"
            old_cli.write_text("#!/bin/sh\necho 10.0.0\n")
            old_cli.chmod(0o755)
            result = self.shell(f'''
offline=true
export PNPM_HOME={str(pnpm_home)!r}
export PATH={str(old)!r}:"$PATH"
node() {{ printf '12.30.1\\n'; }}
npm() {{ printf '%s\\n' {str(root / "missing-prefix")!r}; }}
bootstrap_pnpm
[[ ${{#setup_problems[@]}} -eq 0 ]] && [[ "$(command -v pnpm)" == "$PNPM_HOME/bin/pnpm" ]]
''')
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_bootstrap_pnpm_reads_pinned_version_outside_repo_root(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            prefix = root / "prefix"
            (prefix / "bin").mkdir(parents=True)
            cli = prefix / "bin" / "pnpm"
            cli.write_text("#!/bin/sh\necho 12.30.1\n")
            cli.chmod(0o755)
            outside = root / "outside"
            outside.mkdir()
            result = self.shell(f'''
offline=true
cd {str(outside)!r}
node() {{ [[ "${{@: -1}}" == "$repo_root/webdriverio/package.json" ]] && printf '12.30.1\\n'; }}
npm() {{ printf '%s\\n' {str(prefix)!r}; }}
bootstrap_pnpm
[[ ${{#setup_problems[@]}} -eq 0 ]] && [[ "$(pnpm --version)" == 12.30.1 ]]
''')
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_bootstrap_pnpm_requires_node(self):
        result = self.shell('''
offline=true
command_exists() { [[ "$1" != node ]] && command -v "$1" >/dev/null 2>&1; }
npm() { printf 'npm should not run\\n' >&2; return 99; }
bootstrap_pnpm
printf '%s\\n' "${setup_problems[@]}"
[[ ${#setup_problems[@]} -eq 1 ]]
''')
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("node is unavailable", result.stdout)

    def test_nvm_bin_precedes_an_existing_earlier_runtime(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for name in ("old", "nvm"):
                (root / name).mkdir()
                node = root / name / "node"
                node.write_text("#!/bin/sh\necho v24.0.0\n")
                node.chmod(0o755)
            result = self.shell(f'''
fixture={str(root)!r}
offline=true
export PATH="$fixture/old:$fixture/nvm:$PATH"
nvm() {{ export NVM_BIN="$fixture/nvm"; }}
expected_node_major() {{ printf '24\\n'; }}
bootstrap_nvm
[[ "$(command -v node)" == "$fixture/nvm/node" ]]
''')
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_find_codex_checks_pnpm_home_and_xdg_bin_paths(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            home = root / "home"
            home.mkdir()
            pnpm_home = root / "pnpm-home"
            xdg = root / "xdg"
            for path in (pnpm_home / "bin" / "codex", xdg / "pnpm" / "bin" / "codex"):
                path.parent.mkdir(parents=True)
                path.write_text("#!/bin/sh\nexit 0\n")
                path.chmod(0o755)
            result = self.shell(f'''
HOME={str(home)!r}
export HOME
export PATH="/usr/bin:/bin"
unset PNPM_HOME XDG_DATA_HOME
command_exists() {{ [[ "$1" != codex ]] && command -v "$1" >/dev/null 2>&1; }}
export PNPM_HOME={str(pnpm_home)!r}
found="$(find_codex)"
[[ "$found" == "$PNPM_HOME/bin/codex" ]] || exit 1
unset PNPM_HOME
export XDG_DATA_HOME={str(xdg)!r}
found="$(find_codex)"
[[ "$found" == "$XDG_DATA_HOME/pnpm/bin/codex" ]]
''')
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_prepare_node_dependencies_records_failed_peers_check(self):
        result = self.shell('''
command_exists() { [[ "$1" == pnpm ]]; }
pnpm() {
    if [[ "$1" == peers && "$2" == check ]]; then
        [[ "$PWD" == */jest-msw ]] && return 1
        return 0
    fi
    return 0
}
prepare_node_dependencies
printf '%s\\n' "${setup_problems[@]}"
[[ ${#setup_problems[@]} -eq 1 ]]
''')
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("jest-msw has unmet or conflicting peer dependencies", result.stdout)
        self.assertNotIn("jest-fail-on-console has unmet or conflicting peer dependencies", result.stdout)
        self.assertNotIn("webdriverio has unmet or conflicting peer dependencies", result.stdout)

    def test_global_tools_offline_never_installs_and_uses_pnpm_bin(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "bin").mkdir()
            for name in ("artillery", "mockoon-cli"):
                cli = root / "bin" / name
                cli.write_text("#!/bin/sh\necho ready\n")
                cli.chmod(0o755)
            body = f'''
export PNPM_HOME={str(root)!r}
offline=true
pnpm() {{ touch "$PNPM_HOME/unexpected-download"; return 99; }}
prepare_artillery_tools
[[ "$(command -v artillery)" == "$PNPM_HOME/bin/artillery" ]] &&
[[ ${{#setup_problems[@]}} -eq 0 ]]
'''
            result = self.shell(body)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertFalse((root / "unexpected-download").exists())
            (root / "bin/artillery").write_text("#!/bin/sh\nexit 126\n")
            broken = self.shell(body)
            self.assertNotEqual(broken.returncode, 0)
            self.assertIn("reconnect and rerun preparation", broken.stderr)
            self.assertFalse((root / "unexpected-download").exists())

    def test_global_tools_online_installs_with_pnpm(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            result = self.shell(f'''
export PNPM_HOME={str(root)!r}
offline=false
pnpm() {{ printf '%s\\n' "$@" >"$PNPM_HOME/install-args"; }}
artillery() {{ return 0; }}
mockoon-cli() {{ return 0; }}
prepare_artillery_tools
[[ ${{#setup_problems[@]}} -eq 0 ]]
''')
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            args = (root / "install-args").read_text().splitlines()
            self.assertEqual(args[:3], ["add", "-g", "--ignore-scripts"])
            self.assertEqual({arg.rsplit("@", 1)[0] for arg in args[3:]}, {"artillery", "@mockoon/cli"})

    def test_webdriverio_test_script_is_fail_safe_without_a_posix_shell(self):
        source = Path(__file__).resolve().parents[2] / "webdriverio"
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for name in ("run-tests.mjs", "copy-allure-history.mjs"):
                (root / name).write_text((source / name).read_text(encoding="utf-8"), encoding="utf-8")
            bindir = root / "bin"
            bindir.mkdir()
            pnpm = bindir / "pnpm"
            pnpm.write_text(
                "#!/bin/sh\n"
                "printf '%s\\n' \"$*\" >> \"$PWD/pnpm-calls\"\n"
                "case \"$*\" in\n"
                "  'run clean:allure-results') exit \"${CLEAN_STATUS:-0}\" ;;\n"
                "  'run test:without-report')\n"
                "    printf 'WDIO_HEADLESS=%s\\nALLURE_BUILD_OFFSET=%s\\n' \"${WDIO_HEADLESS-}\" \"${ALLURE_BUILD_OFFSET-}\" > \"$PWD/test-env\"\n"
                "    exit \"${TEST_STATUS:-0}\" ;;\n"
                "  'run generate:allure-report')\n"
                "    touch \"$PWD/report-generated\"\n"
                "    exit \"${REPORT_STATUS:-0}\" ;;\n"
                "esac\n"
                "exit 1\n",
                encoding="utf-8",
            )
            pnpm.chmod(0o755)

            def run_tests(**extra):
                env = os.environ.copy()
                env["PATH"] = f"{bindir}:{env['PATH']}"
                env.update(extra)
                return subprocess.run(
                    ["node", "run-tests.mjs"],
                    cwd=root,
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=30,
                )

            failed_clean = run_tests(CLEAN_STATUS="1")
            self.assertNotEqual(failed_clean.returncode, 0, failed_clean.stdout + failed_clean.stderr)
            self.assertEqual((root / "pnpm-calls").read_text(encoding="utf-8").splitlines(),
                             ["run clean:allure-results"])
            self.assertFalse((root / "report-generated").exists())

            (root / "pnpm-calls").unlink()
            history = root / "allure-report" / "history"
            history.mkdir(parents=True)
            (history / "history.json").write_text("{}", encoding="utf-8")
            failed_tests = run_tests(
                TEST_STATUS="1",
                WDIO_HEADLESS="true",
                ALLURE_BUILD_OFFSET="4",
            )
            self.assertEqual(failed_tests.returncode, 0, failed_tests.stdout + failed_tests.stderr)
            self.assertTrue((root / "report-generated").exists())
            self.assertEqual((root / "_results_" / "allure-raw" / "history" / "history.json").read_text(encoding="utf-8"), "{}")
            self.assertEqual(
                (root / "test-env").read_text(encoding="utf-8").splitlines(),
                ["WDIO_HEADLESS=true", "ALLURE_BUILD_OFFSET=4"],
            )

            (root / "report-generated").unlink()
            failed_report = run_tests(REPORT_STATUS="1")
            self.assertNotEqual(failed_report.returncode, 0, failed_report.stdout + failed_report.stderr)

            missing = root / "fresh"
            missing.mkdir()
            for name in ("run-tests.mjs", "copy-allure-history.mjs"):
                (missing / name).write_text((source / name).read_text(encoding="utf-8"), encoding="utf-8")
            fresh = subprocess.run(
                ["node", "run-tests.mjs"],
                cwd=missing,
                env={**os.environ, "PATH": f"{bindir}:{os.environ['PATH']}"},
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual(fresh.returncode, 0, fresh.stdout + fresh.stderr)
            self.assertTrue((missing / "report-generated").exists())

    def test_prepare_docker_keeps_a_working_host_without_querying_context(self):
        with tempfile.TemporaryDirectory() as directory:
            bindir = Path(directory) / "bin"
            bindir.mkdir()
            docker = bindir / "docker"
            docker.write_text(
                "#!/bin/sh\n"
                "if [ \"$1\" = info ]; then\n"
                "  exit 0\n"
                "fi\n"
                "if [ \"$1\" = context ]; then\n"
                "  echo \"Error: unrecognized command \\`podman context $2\\`\" >&2\n"
                "  exit 125\n"
                "fi\n"
                "exit 1\n"
            )
            docker.chmod(0o755)
            host = "unix:///tmp/example-podman.sock"
            result = self.shell(f'''
export PATH={str(bindir)!r}:$PATH
export DOCKER_HOST={host!r}
prepare_docker
printf 'HOST=%s\\n' "$DOCKER_HOST"
docker_socket_path
''')
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertEqual(result.stdout.splitlines(), [f"HOST={host}", "/tmp/example-podman.sock"])
            self.assertNotIn("context", result.stderr)
            self.assertNotIn("unrecognized command", result.stderr)

            discovery = bindir / "docker"
            discovery.write_text(
                "#!/bin/sh\n"
                "if [ \"$1\" = info ]; then\n"
                "  exit 0\n"
                "fi\n"
                "if [ \"$1\" = context ] && [ \"$2\" = show ]; then\n"
                "  echo default\n"
                "  exit 0\n"
                "fi\n"
                "if [ \"$1\" = context ] && [ \"$2\" = inspect ]; then\n"
                "  echo unix:///tmp/discovered-docker.sock\n"
                "  exit 0\n"
                "fi\n"
                "exit 1\n"
            )
            discovery.chmod(0o755)
            discovered = self.shell(f'''
export PATH={str(bindir)!r}:$PATH
unset DOCKER_HOST
prepare_docker
printf '%s\\n' "$DOCKER_HOST"
''')
            self.assertEqual(discovered.returncode, 0, discovered.stdout + discovered.stderr)
            self.assertEqual(discovered.stdout.strip(), "unix:///tmp/discovered-docker.sock")

    def test_prepare_docker_keeps_an_existing_host_when_podman_has_a_socket(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            bindir = root / "bin"
            bindir.mkdir()
            podman_socket = root / "podman.sock"
            listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            listener.bind(str(podman_socket))
            self.addCleanup(listener.close)
            docker = bindir / "docker"
            docker.write_text(
                "#!/bin/sh\n"
                "case \"$1\" in\n"
                "  info) exit 0 ;;\n"
                "  context)\n"
                "    case \"$2\" in\n"
                "      show) echo default; exit 0 ;;\n"
                "      inspect) exit 0 ;;\n"
                "    esac\n"
                "    ;;\n"
                "esac\n"
                "exit 0\n"
            )
            docker.chmod(0o755)
            podman = bindir / "podman"
            podman.write_text(
                "#!/bin/sh\n"
                "if [ \"$1\" = info ]; then\n"
                f"  printf '%s\\n' {str(podman_socket)!r}\n"
                "  exit 0\n"
                "fi\n"
                "exit 1\n"
            )
            podman.chmod(0o755)
            colima = "unix:///Users/alice/.colima/default/docker.sock"
            preserved = self.shell(f'''
export PATH={str(bindir)!r}:$PATH
system_docker_socket_ready() {{ return 1; }}
export DOCKER_HOST={colima!r}
prepare_docker
printf '%s\\n' "$DOCKER_HOST"
''')
            self.assertEqual(preserved.returncode, 0, preserved.stdout + preserved.stderr)
            self.assertEqual(preserved.stdout.strip(), colima)
            fallback = self.shell(f'''
export PATH={str(bindir)!r}:$PATH
system_docker_socket_ready() {{ return 1; }}
unset DOCKER_HOST
prepare_docker
printf '%s\\n' "$DOCKER_HOST"
''')
            self.assertEqual(fallback.returncode, 0, fallback.stdout + fallback.stderr)
            self.assertEqual(fallback.stdout.strip(), f"unix://{podman_socket}")

    def test_pumba_uses_daemon_socket_override(self):
        script = Path(__file__).with_name("check_all_demos.sh")
        result = subprocess.run([
            "bash", "-c", '''
preflight_script="$1"
set --
source "$preflight_script"
export DOCKER_CONTEXT=tcd
export DOCKER_HOST=unix:///Users/example/.colima/default/docker.sock
export TESTCONTAINERS_DOCKER_SOCKET_OVERRIDE=/var/run/docker.sock
docker_socket_path
''', "test-preflight", str(script),
        ], capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), "/var/run/docker.sock")

    def test_pumba_runs_with_system_bash_and_default_socket(self):
        with tempfile.TemporaryDirectory() as directory:
            result = self.shell(f'''
export temp_root={directory!r}
export DOCKER_CONTEXT=tcd
docker_ready() {{ return 0; }}
docker_socket_path() {{ echo /var/run/docker.sock; }}
docker() {{
    case "$1" in
        logs) echo '64 bytes from target: time=3000 ms' ;;
        network)
            if [[ "$2" == create ]]; then echo exact-network-id; fi ;;
        run)
            printf '%s\\n' "$@" >>"$temp_root/container-args"
            case "$*" in
                *gaiaadm/pumba*) printf '%s\\n' "$@" >"$temp_root/pumba-args" ;;
            esac ;;
    esac
    return 0
}}
export -f docker
run_pumba
''', shell="/bin/bash")
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            args = (Path(directory) / "pumba-args").read_text().splitlines()
            self.assertIn("/var/run/docker.sock:/var/run/docker.sock", args)
            self.assertIn("--pull-image=false", args)
            container_args = (Path(directory) / "container-args").read_text()
            self.assertEqual(container_args.count("--network\nexact-network-id\n"), 2)

    def test_pumba_reports_unknown_qdisc_and_keeps_other_delay_errors_distinct(self):
        for delay_error, expect_netem in (
            ("Error: Specified qdisc kind is unknown.", True),
            ("Error: container not found", False),
        ):
            with self.subTest(delay_error=delay_error):
                with tempfile.TemporaryDirectory() as directory:
                    result = self.shell(f'''
export temp_root={directory!r}
export DOCKER_CONTEXT=tcd
docker_ready() {{ return 0; }}
docker_socket_path() {{ echo /var/run/docker.sock; }}
docker() {{
    case "$1" in
        logs) echo '64 bytes from target: time=1 ms' ;;
        network)
            if [[ "$2" == create ]]; then echo exact-network-id; fi
            if [[ "$2" == ls ]]; then touch "$temp_root/cleanup-ran"; fi ;;
        run)
            case "$*" in
                *gaiaadm/pumba*)
                    # The cleanup before the demo already left a marker.
                    rm -f "$temp_root/cleanup-ran"
                    echo {delay_error!r} >&2
                    return 1 ;;
            esac ;;
    esac
    return 0
}}
export -f docker
run_pumba
''', shell="/bin/bash")
                    self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
                    self.assertIn("Pumba could not apply the network delay", result.stderr)
                    self.assertTrue((Path(directory) / "cleanup-ran").exists())
                    if expect_netem:
                        self.assertIn("Specified qdisc kind is unknown", result.stderr)
                        self.assertIn("Check netem support on the container host", result.stderr)
                    else:
                        self.assertNotIn("qdisc", result.stderr)
                        self.assertNotIn("netem", result.stderr)
                        self.assertNotIn("container not found", result.stderr)

    def test_pumba_cleanup_removes_only_selected_ids_and_can_repeat(self):
        cleanup = Path(__file__).resolve().parents[2] / "pumba/cleanup.sh"
        with tempfile.TemporaryDirectory() as directory:
            result = self.shell(f'''
export fixture={directory!r}
docker() {{
    case "$*" in
        'ps --all --quiet --filter label=testing-toolbox.pumba=presentation')
            [[ -f "$fixture/container-removed" ]] || echo container-id ;;
        'rm --force container-id') touch "$fixture/container-removed" ;;
        'network ls --quiet --filter label=testing-toolbox.pumba=presentation')
            [[ -f "$fixture/network-one" ]] || echo network-one
            [[ -f "$fixture/network-two" ]] || echo network-two ;;
        'network rm network-one') touch "$fixture/network-one" ;;
        'network rm network-two') touch "$fixture/network-two" ;;
        *) echo "unexpected Docker operation: $*" >&2; return 99 ;;
    esac
    return 0
}}
export -f docker
/bin/bash {str(cleanup)!r} && /bin/bash {str(cleanup)!r}
''')
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertEqual(sorted(p.name for p in Path(directory).iterdir()),
                             ["container-removed", "network-one", "network-two"])

    def test_launcher_failure_cannot_reuse_allure_results(self):
        script = Path(__file__).with_name("check_all_demos.sh")
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            raw = root / "webdriverio/_results_/allure-raw"
            raw.mkdir(parents=True)
            (root / "webdriverio/allure-report/history").mkdir(parents=True)
            for index, (name, status, message) in enumerate([
                ("should login with valid credentials", "passed", ""),
                ("should login with valid credentials failing", "failed", "deliberate failure"),
                ("should login with valid credentials sometimes", "failed", "Random failure triggered"),
            ]):
                (raw / f"{index}-result.json").write_text(json.dumps({
                    "name": name, "fullName": name, "status": status,
                    "statusDetails": {"message": message},
                }))
            result = subprocess.run([
                "bash", "-c", '''
preflight_script="$1"
fixture="$2"
set --
source "$preflight_script"
repo_root="$fixture"
temp_root="$fixture"
prepare_ffmpeg() { :; }
pnpm() {
    if [[ "${1:-}" == exec && "${2:-}" == tsc ]]; then
        return 0
    fi
    printf 'WDIO_HEADLESS=%s\n' "${WDIO_HEADLESS-unset}"
    echo "Simulated launcher failure" >&2
    return 126
}
run_webdriverio
''', "test-preflight", str(script), str(root),
            ], capture_output=True, text=True, timeout=30)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("WDIO_HEADLESS=true", result.stderr)
            self.assertIn("no test results were found", result.stdout)
            self.assertNotIn("WebDriverIO history run 2", result.stdout)
            self.assertFalse(list(raw.glob("*-result.json")))

    def test_webdriverio_typecheck_failure_stops_online_and_offline(self):
        script = Path(__file__).with_name("check_all_demos.sh").resolve()
        repo = script.parents[2]
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "webdriverio").mkdir()
            for mode, repo_root in (("online", root), ("offline", repo)):
                log = root / f"{mode}-pnpm.log"
                result = subprocess.run([
                    "bash", "-c", '''
preflight_script="$1"
mode="$2"
fixture="$3"
checkout="$4"
log="$5"
set --
source "$preflight_script"
temp_root="$fixture"
pnpm() {
    printf '%s\\n' "$*" >>"$log"
    if [[ "${1:-}" == exec && "${2:-}" == tsc ]]; then
        echo 'webdriverio type error' >&2
        return 2
    fi
    echo 'browser launch' >&2
    return 99
}
java() { :; }
python3() { :; }
ffmpeg() { return 0; }
prepare_ffmpeg() { :; }
if [[ "$mode" == offline ]]; then
    offline=true
    repo_root="$checkout"
else
    offline=false
    repo_root="$fixture"
fi
run_webdriverio
''', "test-preflight", str(script), mode, str(root), str(repo), str(log),
                ], capture_output=True, text=True, timeout=30)
                output = result.stdout + result.stderr
                self.assertNotEqual(result.returncode, 0, output)
                self.assertIn("WebdriverIO type checking failed", result.stderr)
                self.assertEqual(log.read_text().splitlines(), ["exec tsc"])
                self.assertNotIn("browser launch", output)
                self.assertNotIn("WebDriverIO history run", output)


class CheckResultsTest(unittest.TestCase):
    def test_cp1252_console_keeps_unicode_job_summary(self):
        script = Path(__file__).with_name("check_results.py").resolve()
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            report = root / "artillery.json"
            report.write_text(json.dumps({"aggregate": {"counters": {
                "http.requests": 1,
                "http.codes.200": 1,
                "vusers.failed": 0,
            }}}), encoding="utf-8")
            summary = root / "summary.md"
            env = os.environ.copy()
            env["PYTHONIOENCODING"] = "cp1252"
            env["GITHUB_STEP_SUMMARY"] = str(summary)

            result = subprocess.run([
                "python3", str(script), "--format", "artillery",
                "--path", str(report), "--title", "artillery",
            ], env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=30)

            self.assertEqual(result.returncode, 0, result.stderr.decode("cp1252"))
            self.assertIn("OK: 4 result(s) checked", result.stdout.decode("cp1252"))
            self.assertIn("✅", summary.read_text(encoding="utf-8"))

    def test_cp1252_console_handles_unicode_failure_annotation(self):
        script = Path(__file__).with_name("check_results.py").resolve()
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            report = root / "artillery.json"
            report.write_text(json.dumps({"aggregate": {"counters": {
                "http.requests": 1,
                "http.codes.200": 1,
                "vusers.failed": 0,
                "errors.💥": 1,
            }}}), encoding="utf-8")
            summary = root / "summary.md"
            env = os.environ.copy()
            env["PYTHONIOENCODING"] = "cp1252"
            env["GITHUB_STEP_SUMMARY"] = str(summary)

            result = subprocess.run([
                "python3", str(script), "--format", "artillery",
                "--path", str(report), "--title", "artillery",
            ], env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=30)

            self.assertEqual(result.returncode, 1, result.stderr.decode("cp1252"))
            self.assertNotIn("UnicodeEncodeError", result.stderr.decode("cp1252"))
            self.assertIn(r"errors.\U0001f4a5", result.stdout.decode("cp1252"))
            self.assertIn("💥", summary.read_text(encoding="utf-8"))

    def test_gradle_reads_passed_failed_error_skipped_and_empty_directory(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.assertEqual(read_gradle(root), [])
            (root / "TEST-demo.xml").write_text("""\
<testsuite>
  <testcase classname="demo.Sample" name="passes"/>
  <testcase classname="demo.Sample" name="fails">
    <failure type="AssertionError" message="expected true">stack</failure>
  </testcase>
  <testcase classname="demo.Sample" name="errors">
    <error type="IllegalStateException" message="boom">trace</error>
  </testcase>
  <testcase classname="demo.Sample" name="skips">
    <skipped/>
  </testcase>
</testsuite>
""", encoding="utf-8")
            results = {result.name: result for result in read_gradle(root)}
            self.assertEqual(results["demo.Sample.passes"].status, "passed")
            self.assertEqual(results["demo.Sample.fails"].status, "failed")
            self.assertIn("AssertionError: expected true", results["demo.Sample.fails"].message)
            self.assertEqual(results["demo.Sample.errors"].status, "failed")
            self.assertIn("IllegalStateException: boom", results["demo.Sample.errors"].message)
            self.assertEqual(results["demo.Sample.skips"].status, "skipped")

    def test_jest_reads_passed_failed_skipped_and_crashed_suites(self):
        with tempfile.TemporaryDirectory() as directory:
            report = Path(directory) / "jest.json"
            report.write_text(json.dumps({"testResults": [
                {"name": "passed suite", "status": "passed", "assertionResults": [
                    {"fullName": "adds", "status": "passed", "failureMessages": []},
                ]},
                {"name": "failed suite", "status": "failed", "assertionResults": [
                    {"fullName": "breaks", "status": "failed", "failureMessages": ["expected 1"]},
                ]},
                {"name": "skipped suite", "status": "pending", "assertionResults": [
                    {"title": "later", "status": "pending", "failureMessages": []},
                ]},
                {"name": "crashed suite", "status": "failed", "message": "worker exited",
                 "assertionResults": []},
            ]}), encoding="utf-8")
            results = {result.name: result for result in read_jest(report)}
            self.assertEqual(results["adds"].status, "passed")
            self.assertEqual(results["breaks"].status, "failed")
            self.assertEqual(results["breaks"].message, "expected 1")
            self.assertEqual(results["later"].status, "skipped")
            self.assertEqual(results["crashed suite"].status, "failed")
            self.assertEqual(results["crashed suite"].message, "worker exited")

    def test_allure_reads_passed_failed_broken_skipped_and_empty_directory(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.assertEqual(read_allure(root), [])
            cases = {
                "passed-result.json": {"fullName": "passes", "status": "passed"},
                "failed-result.json": {"name": "fails", "status": "failed",
                                       "statusDetails": {"message": "nope", "trace": "stack"}},
                "broken-result.json": {"fullName": "breaks", "status": "broken",
                                       "statusDetails": {"message": "crash"}},
                "skipped-result.json": {"fullName": "skips", "status": "skipped"},
            }
            for name, case in cases.items():
                (root / name).write_text(json.dumps(case), encoding="utf-8")
            results = {result.name: result for result in read_allure(root)}
            self.assertEqual(results["passes"].status, "passed")
            self.assertEqual(results["fails"].status, "failed")
            self.assertIn("nope", results["fails"].message)
            self.assertEqual(results["breaks"].status, "failed")
            self.assertIn("crash", results["breaks"].message)
            self.assertEqual(results["skips"].status, "skipped")

    def test_parse_expectations_reads_name_and_optional_message_patterns(self):
        expectations = parse_expectations("\n demo failure :: expected boom \n\nplain name\n")
        self.assertEqual(len(expectations), 2)
        self.assertTrue(expectations[0][0].search("demo failure here"))
        self.assertTrue(expectations[0][1].search("saw expected boom"))
        self.assertTrue(expectations[1][0].search("plain name"))
        self.assertIsNone(expectations[1][1])
        self.assertEqual(parse_expectations(None), [])

    def test_judge_covers_expected_tolerated_and_unexpected_outcomes(self):
        empty_rows, empty_problems = judge([], [], [])
        self.assertEqual(empty_rows, [])
        self.assertEqual(empty_problems, ["no test results were found, so the demo did not run at all"])

        expect = parse_expectations("built-in failure::expected boom")
        _, passed_problems = judge([Result("built-in failure", "passed")], expect, [])
        self.assertTrue(any("MUST FAIL" in problem for problem in passed_problems))

        _, matched_problems = judge(
            [Result("built-in failure", "failed", "expected boom")], expect, [])
        self.assertEqual(matched_problems, [])

        _, wrong_problems = judge(
            [Result("built-in failure", "failed", "different reason")], expect, [])
        self.assertTrue(any("wrong reason" in problem for problem in wrong_problems))

        _, missing_problems = judge([Result("other test", "passed")], expect, [])
        self.assertTrue(any("no test matched the expected failure" in problem for problem in missing_problems))

        may_fail = parse_expectations("flaky demo::timeout")
        _, may_pass_problems = judge([Result("flaky demo", "passed")], [], may_fail)
        self.assertEqual(may_pass_problems, [])

        _, may_match_problems = judge(
            [Result("flaky demo", "failed", "timeout waiting")], [], may_fail)
        self.assertEqual(may_match_problems, [])

        _, may_wrong_problems = judge(
            [Result("flaky demo", "failed", "assertion failed")], [], may_fail)
        self.assertTrue(any("wrong reason" in problem for problem in may_wrong_problems))

        _, unexpected_fail = judge([Result("ordinary test", "failed", "boom")], [], [])
        self.assertTrue(any("FAILED" in problem for problem in unexpected_fail))

        _, unexpected_skip = judge([Result("ordinary test", "skipped")], [], [])
        self.assertTrue(any("SKIPPED" in problem for problem in unexpected_skip))

    def test_skipped_may_fail_test_is_reported_as_skipped(self):
        rows, problems = judge(
            [Result("flaky test", "skipped", "")],
            [],
            parse_expectations("flaky test::Random failure"),
        )
        self.assertEqual(len(problems), 1)
        self.assertIn("SKIPPED", problems[0])
        self.assertNotIn("wrong reason", problems[0])
        self.assertEqual(rows[0][2], "SKIPPED: ")
        self.assertFalse(rows[0][3])

    def test_jest_reports_suite_failure_when_assertions_passed(self):
        with tempfile.TemporaryDirectory() as directory:
            report = Path(directory) / "jest.json"
            report.write_text(json.dumps({"testResults": [{
                "name": "backend-service.test.ts",
                "status": "failed",
                "message": "afterAll hook threw",
                "assertionResults": [{
                    "fullName": "starts the server",
                    "status": "passed",
                    "failureMessages": [],
                }],
            }]}), encoding="utf-8")
            results = read_jest(report)
            self.assertEqual(
                [(result.name, result.status, result.message) for result in results],
                [
                    ("starts the server", "passed", ""),
                    ("backend-service.test.ts", "failed", "afterAll hook threw"),
                ],
            )
            _, problems = judge(results, [], [])
            self.assertTrue(any("backend-service.test.ts" in problem for problem in problems))
            self.assertTrue(any("afterAll hook threw" in problem for problem in problems))

    def test_jest_keeps_a_normal_assertion_failure_without_a_suite_row(self):
        with tempfile.TemporaryDirectory() as directory:
            report = Path(directory) / "jest.json"
            report.write_text(json.dumps({"testResults": [{
                "name": "console.test.ts",
                "status": "failed",
                "message": "assertion failed",
                "assertionResults": [{
                    "fullName": "should fail on error",
                    "status": "failed",
                    "failureMessages": ["console.error"],
                }],
            }]}), encoding="utf-8")
            results = read_jest(report)
            self.assertEqual(
                [(result.name, result.status, result.message) for result in results],
                [("should fail on error", "failed", "console.error")],
            )

    def test_missing_jest_and_artillery_results_fail_cleanly(self):
        script = Path(__file__).with_name("check_results.py").resolve()
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            missing = root / "missing.json"
            for fmt in ("jest", "artillery"):
                summary = root / f"{fmt}-summary.md"
                env = os.environ.copy()
                env["GITHUB_STEP_SUMMARY"] = str(summary)
                result = subprocess.run([
                    "python3", str(script), "--format", fmt,
                    "--path", str(missing), "--title", fmt,
                ], env=env, capture_output=True, text=True, timeout=30)
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertNotIn("Traceback", result.stderr)
                self.assertNotIn("FileNotFoundError", result.stderr)
                self.assertIn("no test results were found", result.stdout)
                self.assertIn("no test results were found", summary.read_text(encoding="utf-8"))

    def test_markdown_summary_escapes_pipes_in_cartesian_test_names(self):
        script = Path(__file__).with_name("check_results.py").resolve()
        name = "[1] length = 8 | alpha = true | numeric = true | uppercase = true | symbols = true"
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            results = root / "results"
            results.mkdir()
            (results / "TEST-PasswordGeneratorTest.xml").write_text(
                "<testsuite>"
                '<testcase classname="ch.fmartin.PasswordGeneratorTest" '
                f'name="{name}"/>'
                "</testsuite>",
                encoding="utf-8",
            )
            summary = root / "summary.md"
            env = os.environ.copy()
            env["GITHUB_STEP_SUMMARY"] = str(summary)

            result = subprocess.run([
                "python3", str(script), "--format", "gradle",
                "--path", str(results), "--title", "junit-pioneer",
            ], env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=30)

            self.assertEqual(result.returncode, 0, result.stderr.decode())
            text = summary.read_text(encoding="utf-8")
            row = next(line for line in text.splitlines() if "PasswordGeneratorTest" in line)
            self.assertIn(
                "ch.fmartin.PasswordGeneratorTest.[1] length = 8 \\| alpha = true \\| "
                "numeric = true \\| uppercase = true \\| symbols = true",
                row,
            )
            cells = []
            current = []
            escaped = False
            for char in row.strip()[1:-1]:
                if escaped:
                    current.append(char)
                    escaped = False
                elif char == "\\":
                    current.append(char)
                    escaped = True
                elif char == "|":
                    cells.append("".join(current).strip())
                    current = []
                else:
                    current.append(char)
            cells.append("".join(current).strip())
            self.assertEqual(len(cells), 3, row)
            self.assertEqual(cells[1], "passed")
            self.assertIn("passed", cells[2])
            self.assertIn(row, result.stdout.decode())

    def write_gradle_stub(self, demo, body):
        launcher = demo / "gradlew"
        launcher.write_text("#!/bin/sh\n" + body)
        launcher.chmod(0o755)

    def run_gradle_tests(self, demo):
        script = Path(__file__).with_name("run_gradle_tests.sh").resolve()
        env = os.environ.copy()
        env["GRADLE_MAVEN_RETRY_ATTEMPTS"] = "3"
        env["GRADLE_MAVEN_RETRY_DELAY"] = "0"
        env["GRADLE_TEST_LOG"] = "gradle-test.log"
        return subprocess.run(
            ["bash", str(script)],
            cwd=demo,
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
        )

    def check_gradle_results(self, demo, expect_fail=""):
        script = Path(__file__).with_name("check_results.py").resolve()
        summary = demo / "summary.md"
        env = os.environ.copy()
        env["GRADLE_TEST_LOG"] = "gradle-test.log"
        env["GITHUB_STEP_SUMMARY"] = str(summary)
        if expect_fail:
            env["CHECK_EXPECT_FAIL"] = expect_fail
        else:
            env.pop("CHECK_EXPECT_FAIL", None)
        result = subprocess.run(
            ["python3", str(script), "--format", "gradle", "--path", "build/test-results/test",
             "--title", "demo"],
            cwd=demo,
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
        )
        return result, summary.read_text(encoding="utf-8") if summary.exists() else ""

    def test_transient_maven_429_is_retried_and_then_runs_the_tests(self):
        with tempfile.TemporaryDirectory() as directory:
            demo = Path(directory)
            self.write_gradle_stub(demo, '''
count_file=attempts
count=0
[ -f "$count_file" ] && count=$(cat "$count_file")
count=$((count + 1))
echo "$count" > "$count_file"
if [ "$count" -eq 1 ]; then
  echo "Could not GET 'https://repo.maven.apache.org/maven2/org/instancio/instancio-core/6.2.2/instancio-core-6.2.2.pom'. Received status code 429 from server: Too Many Requests"
  exit 1
fi
mkdir -p build/test-results/test
cat > build/test-results/test/TEST-demo.xml <<'EOF'
<testsuite><testcase classname="demo.Sample" name="passes"/></testsuite>
EOF
exit 0
''')
            run = self.run_gradle_tests(demo)
            self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
            self.assertEqual((demo / "attempts").read_text().strip(), "2")
            checked, summary = self.check_gradle_results(demo)
            self.assertEqual(checked.returncode, 0, checked.stdout + checked.stderr)
            self.assertIn("demo.Sample.passes", summary)

    def test_persistent_maven_429_still_fails_and_stays_in_the_summary(self):
        with tempfile.TemporaryDirectory() as directory:
            demo = Path(directory)
            self.write_gradle_stub(demo, '''
count_file=attempts
count=0
[ -f "$count_file" ] && count=$(cat "$count_file")
count=$((count + 1))
echo "$count" > "$count_file"
echo "* What went wrong:"
echo "Could not resolve all files for configuration ':testCompileClasspath'."
echo "Could not GET 'https://repo.maven.apache.org/maven2/redis/clients/jedis/8.1.0/jedis-8.1.0.pom'. Received status code 429 from server: Too Many Requests"
exit 1
''')
            run = self.run_gradle_tests(demo)
            self.assertNotEqual(run.returncode, 0, run.stdout + run.stderr)
            self.assertEqual((demo / "attempts").read_text().strip(), "3")
            checked, summary = self.check_gradle_results(demo)
            self.assertNotEqual(checked.returncode, 0, checked.stdout + checked.stderr)
            self.assertIn("429", summary)
            self.assertIn("Too Many Requests", summary)
            self.assertIn("no test results were found", summary)

    def test_failed_gradle_test_is_not_retried_and_stays_failed(self):
        with tempfile.TemporaryDirectory() as directory:
            demo = Path(directory)
            self.write_gradle_stub(demo, '''
count_file=attempts
count=0
[ -f "$count_file" ] && count=$(cat "$count_file")
count=$((count + 1))
echo "$count" > "$count_file"
mkdir -p build/test-results/test
cat > build/test-results/test/TEST-demo.xml <<'EOF'
<testsuite><testcase classname="demo.Sample" name="fails"><failure message="boom">boom</failure></testcase></testsuite>
EOF
echo "1 test failed"
exit 1
''')
            run = self.run_gradle_tests(demo)
            self.assertNotEqual(run.returncode, 0, run.stdout + run.stderr)
            self.assertEqual((demo / "attempts").read_text().strip(), "1")
            checked, summary = self.check_gradle_results(demo)
            self.assertNotEqual(checked.returncode, 0, checked.stdout + checked.stderr)
            self.assertIn("FAILED", summary)

            expected, expected_summary = self.check_gradle_results(
                demo, expect_fail="demo.Sample.fails::boom")
            self.assertEqual(expected.returncode, 0, expected.stdout + expected.stderr)
            self.assertIn("fails on purpose, as expected", expected_summary)


class HistoryTest(unittest.TestCase):
    def test_repeated_legacy_failures_keep_original_mode_and_prior_outcome(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repo = (root / "repo").resolve()
            for name in ("one", "two"):
                run = root / f"testing-toolbox-preflight-log.{name}"
                run.mkdir()
                (run / "preflight.log").write_text(
                    f"Repository: {repo}\nOffline mode.\nSetup problem: old pnpm\n"
                    "== Summary ==\nFailed checks:\n  - Jest\nDiagnostic logs: elsewhere\n"
                    "== Codex repair ==\nInternet access detected.\nAll demos are prepared and checked.\n")
                (run / "codex-last-message.txt").write_text("Claimed fixed after online run")
            runs = recent_runs(repo, root / "current", [root])
            self.assertEqual(len(runs), 2)
            self.assertTrue(all(run[2:4] == ("failed", "offline") for run in runs))
            report = render(runs)
            self.assertIn("2 runs: Setup problem: old pnpm", report)
            self.assertIn("Claimed fixed after online run", report)
            self.assertNotIn("All demos are prepared and checked", report)

    def test_history_filters_age_checkout_current_and_limits_count(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repo = root / "repo"
            now = time.time()
            for index in range(16):
                run = root / f"run-{index}"
                run.mkdir()
                (run / "repository.txt").write_text(str(repo if index != 0 else root / "other"))
                log = run / "preflight.log"
                log.write_text("Offline mode.\nProblem: missing cache\n")
                os.utime(log, (now - index, now - index))
            old = root / "run-1/preflight.log"
            os.utime(old, (now - 49 * 3600, now - 49 * 3600))
            runs = recent_runs(repo, root / "run-2", [root, root], now)
            self.assertEqual(len(runs), 12)
            self.assertEqual(runs[0][1].name, "run-3")
            self.assertNotIn(root / "run-0", [run[1] for run in runs])


class SharedDemoChecksTest(unittest.TestCase):
    def report_check(self, *args):
        script = Path(__file__).with_name("check_webdriverio_report.py").resolve()
        return subprocess.run(
            ["python3", str(script), *args],
            capture_output=True, text=True, timeout=30,
        )

    def write_flaky_report(self, report, *, flaky, statuses):
        cases = Path(report) / "data" / "test-cases"
        cases.mkdir(parents=True)
        (cases / "flaky.json").write_text(json.dumps({
            "name": "should login with valid credentials sometimes",
            "flaky": flaky,
            "extra": {"history": {"items": [{"status": status} for status in statuses]}},
        }))

    def test_demo_expectations_are_the_shared_source(self):
        script = Path(__file__).with_name("demo_expectations.py").resolve()
        expected = {
            ("junit-assertj", "expect-fail"): r"PersonRepositoryTest\.getPeopleBornIn::Smith",
            ("junit-pioneer", "expect-fail"): (
                r"alpha = false \| numeric = false \| uppercase = false \| symbols = false::IllegalArgumentException"
            ),
            ("junit-pioneer", "may-fail"): r"PasswordGeneratorTest::must contain|to contain at least one",
            ("jest-fail-on-console", "expect-fail"): r"should fail on error::console\.error",
            ("webdriverio", "expect-fail"): "should login with valid credentials failing",
            ("webdriverio", "may-fail"): "should login with valid credentials sometimes::Random failure triggered",
            ("junit-awaitility", "expect-fail"): "",
        }
        for (demo, field), value in expected.items():
            result = subprocess.run(
                ["python3", str(script), demo, field],
                capture_output=True, text=True, timeout=30,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout, value + "\n")
        ci = Path(__file__).parents[1].joinpath("workflows", "ci.yml").read_text()
        preflight = Path(__file__).with_name("check_all_demos.sh").read_text()
        self.assertIn("demo_expectations.py", ci)
        self.assertIn("demo_expectations.py", preflight)
        self.assertIn("check_webdriverio_report.py", ci)
        self.assertIn("check_webdriverio_report.py", preflight)
        for pattern in (
            "PersonRepositoryTest",
            "should fail on error::console",
            "should login with valid credentials failing",
        ):
            self.assertNotIn(pattern, ci)
            self.assertNotIn(pattern, preflight)

    def test_flaky_report_requires_mark_and_representative_history(self):
        reference = Path(__file__).parents[2] / "webdriverio" / "allure-report-reference"
        accepted = self.report_check("verify-flaky", "--report", str(reference))
        self.assertEqual(accepted.returncode, 0, accepted.stderr)
        self.assertIn("Verified Allure Flaky mark", accepted.stdout)

        with tempfile.TemporaryDirectory() as directory:
            report = Path(directory)
            self.write_flaky_report(report, flaky=True, statuses=["passed", "failed"] * 3)
            self.assertEqual(self.report_check("verify-flaky", "--report", str(report)).returncode, 0)

            short = report / "short"
            self.write_flaky_report(short, flaky=True, statuses=["passed", "passed", "failed", "failed"])
            short_result = self.report_check("verify-flaky", "--report", str(short))
            self.assertNotEqual(short_result.returncode, 0)
            self.assertIn("expected at least 3 of each", short_result.stderr)

            unmarked = report / "unmarked"
            self.write_flaky_report(unmarked, flaky=False, statuses=["passed", "failed"] * 3)
            unmarked_result = self.report_check("verify-flaky", "--report", str(unmarked))
            self.assertNotEqual(unmarked_result.returncode, 0)
            self.assertIn("did not mark the random test as flaky", unmarked_result.stderr)

    def test_failure_video_must_exist_and_decode(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            results = root / "results"
            results.mkdir()
            missing = self.report_check("check-video", "--results", str(results), "--ffmpeg", "ffmpeg")
            self.assertNotEqual(missing.returncode, 0)
            self.assertIn("no video attachment", missing.stderr)

            (results / "fail-result.json").write_text(json.dumps({
                "name": "should login with valid credentials failing",
                "attachments": [{"type": "video/webm", "source": "failure.webm"}],
            }))
            absent = self.report_check("check-video", "--results", str(results), "--ffmpeg", "ffmpeg")
            self.assertNotEqual(absent.returncode, 0)
            self.assertIn("no video attachment", absent.stderr)

            (results / "failure.webm").write_bytes(b"webm")
            decoder = root / "ffmpeg"
            decoder.write_text("#!/bin/sh\nexit 0\n")
            decoder.chmod(0o755)
            decoded = self.report_check(
                "check-video", "--results", str(results), "--ffmpeg", str(decoder),
            )
            self.assertEqual(decoded.returncode, 0, decoded.stderr)

            decoder.write_text("#!/bin/sh\necho 'invalid data' >&2\nexit 1\n")
            rejected = self.report_check(
                "check-video", "--results", str(results), "--ffmpeg", str(decoder),
            )
            self.assertNotEqual(rejected.returncode, 0)
            self.assertIn("not playable", rejected.stderr)


if __name__ == "__main__":
    unittest.main()
