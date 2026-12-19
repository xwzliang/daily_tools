import os
from pathlib import Path
import signal
import subprocess
import tempfile
import time
import unittest


SCRIPT = Path(__file__).resolve().parents[1] / "kill_process_all"


class KillProcessAllTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.procs = []
        self.token = f"kpa{os.getpid()}_{time.monotonic_ns()}"

    def tearDown(self):
        for proc in self.procs:
            if proc.poll() is None:
                try:
                    proc.kill()
                except ProcessLookupError:
                    pass
                proc.wait(timeout=5)
            for stream in (proc.stdout, proc.stderr):
                if stream is not None:
                    stream.close()

    def spawn_named(self, name, script, subdir=None, extra_args=()):
        directory = self.root if subdir is None else self.root / subdir
        directory.mkdir(parents=True, exist_ok=True)
        exe = directory / name
        if not exe.exists():
            exe.symlink_to("/bin/bash")
        ready_file = self.root / f"ready_{len(self.procs)}"
        proc = subprocess.Popen(
            [str(exe), "-c", script, str(exe), str(ready_file), *extra_args],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        self.procs.append(proc)
        deadline = time.monotonic() + 5.0
        while not ready_file.exists():
            if proc.poll() is not None:
                stdout, stderr = proc.communicate()
                self.fail(f"Helper process exited early: rc={proc.returncode} stdout={stdout!r} stderr={stderr!r}")
            if time.monotonic() > deadline:
                self.fail(f"Timed out waiting for {name} to become ready")
            time.sleep(0.02)
        return proc

    def invoke(self, *args, env_overrides=None, bash="/bin/bash"):
        env = os.environ.copy()
        env["KILL_PROCESS_ALL_GRACE_SECONDS"] = "0.5"
        if env_overrides:
            env.update(env_overrides)
        return subprocess.run(
            [bash, str(SCRIPT), *args],
            capture_output=True,
            text=True,
            env=env,
            timeout=15,
        )

    def test_kills_case_insensitive_process_ignoring_sigint_and_not_false_positives(self):
        ignore_sigint = """
trap '' INT
echo ready > "$1"
while true; do
    sleep 0.1
done
"""
        # Simulates Google Chrome (capitalized, spaces in name, ignores SIGINT)
        chrome = self.spawn_named(f"Google Chrome {self.token}", ignore_sigint)

        # Simulates ChromeRemoteDesktopHost.app/Contents/MacOS/remoting_me2me_host
        remoting = self.spawn_named(
            "remoting_me2me_host",
            ignore_sigint,
            subdir=f"ChromeRemoteDesktopHost_{self.token}.app/Contents/MacOS",
        )

        # Simulates aria2c with Chrome in its --user-agent argument
        aria = self.spawn_named(
            "aria2c",
            ignore_sigint,
            extra_args=(f"--user-agent=Chrome/{self.token}",),
        )

        result = self.invoke(f"chrome {self.token}")
        self.assertEqual(result.returncode, 0, result.stderr)
        chrome.wait(timeout=5)
        self.assertEqual(chrome.returncode, -signal.SIGTERM)
        self.assertIsNone(remoting.poll(), "Process whose parent dir contains query should not be killed")
        self.assertIsNone(aria.poll(), "Process whose args contain query should not be killed")

    def test_signals_top_level_parent_before_helper_child(self):
        child_exe = self.root / f"Google Chrome Helper {self.token}"
        child_exe.symlink_to("/bin/bash")
        marker = self.root / "clean_shutdown.txt"

        parent_script = f"""
trap '' INT
"{child_exe}" -c 'while true; do sleep 0.1; done' &
child_pid=$!
on_term() {{
    if kill -0 "$child_pid" 2>/dev/null; then
        echo child_still_alive_on_parent_sigterm > "{marker}"
        kill -TERM "$child_pid" 2>/dev/null || true
        wait "$child_pid" 2>/dev/null || true
    fi
    exit 0
}}
trap on_term TERM
echo "$child_pid" > "$1"
while true; do
    sleep 0.1
done
"""
        parent = self.spawn_named(f"Google Chrome {self.token}", parent_script)
        result = self.invoke(self.token)
        self.assertEqual(result.returncode, 0, result.stderr)
        parent.wait(timeout=5)
        self.assertEqual(parent.returncode, 0)
        self.assertEqual(marker.read_text().strip(), "child_still_alive_on_parent_sigterm")

    def test_escalates_to_sigkill_when_sigterm_ignored(self):
        stubborn = """
trap '' INT TERM
echo ready > "$1"
while true; do
    sleep 0.1
done
"""
        proc = self.spawn_named(f"Google Chrome {self.token}", stubborn)
        result = self.invoke(f"chrome {self.token}")
        self.assertEqual(result.returncode, 0, result.stderr)
        proc.wait(timeout=5)
        self.assertEqual(proc.returncode, -signal.SIGKILL)

    def test_never_kills_chrome_remote_desktop_even_when_name_matches(self):
        loop = """
echo ready > "$1"
while true; do
    sleep 0.1
done
"""
        crd_bin = self.spawn_named(f"chrome-remote-desktop-host-{self.token}", loop)
        crd_app = self.spawn_named(
            f"remoting_me2me_host_{self.token}",
            loop,
            subdir="ChromeRemoteDesktopHost.app/Contents/MacOS",
        )
        crd_space = self.spawn_named(f"Chrome Remote Desktop Host {self.token}", loop)

        result = self.invoke(self.token)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), f"{self.token} isn't running.")
        self.assertIsNone(crd_bin.poll())
        self.assertIsNone(crd_app.poll())
        self.assertIsNone(crd_space.poll())

    def test_not_running_prints_message_and_exits_zero(self):
        missing = f"nonexistent_{self.token}"
        result = self.invoke(missing)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), f"{missing} isn't running.")


if __name__ == "__main__":
    unittest.main()
