#!/usr/bin/env python3
"""Real-process tests for Bloodrun orchestration.

Usage:
  python3 app/orch_pty_test.py <workspace-root> [path-to-orchhost-binary]

If <path-to-orchhost-binary> is omitted, builds `app.orchhost.main` with the
pinned Blood toolchain into a fresh mktemp dir. All spawned processes get
SSH_CONNECTION=test and BLOODRUN_NOTIFY=off. Never calls a model or network.
"""
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time

ROOT_WS = os.path.abspath(sys.argv[1]) if len(sys.argv) > 1 else os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))


def find_blood():
    env_b = os.environ.get("BLOOD")
    if env_b and os.path.exists(env_b):
        return env_b
    cand = os.path.expanduser("~/.blood/bin/blood")
    if os.path.exists(cand):
        return cand
    return "blood"


def clean_env(extra=None):
    e = dict(os.environ)
    e.pop("BLOODRUN_SOCK", None)
    e.pop("BLOODRUN_TOKEN", None)
    e["SSH_CONNECTION"] = "test"
    e["BLOODRUN_NOTIFY"] = "off"
    if extra:
        e.update(extra)
    return e


def build_host(tmpdir):
    out = os.path.join(tmpdir, "orch_host_bin")
    db = os.path.join(tmpdir, "bdb")
    env = clean_env({"BLOOD_DB": db})
    subprocess.run(
        [find_blood(), "build", "app.orchhost.main", "-o", out],
        cwd=ROOT_WS, env=env, check=True, timeout=300,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
    )
    return out


def extract_fake_py():
    text = open(os.path.join(ROOT_WS, "app/orch_util_tests.blood"), encoding="utf-8").read()
    m = re.search(r'fn ou_fake_python\(\) -> str \{\s*r#"(.*?)\n"#', text, re.S)
    assert m, "could not extract fake python source from orch_util_tests.blood"
    body = m.group(1)
    assert "$" not in body, "fixture body must not contain '$'"
    return body


def find_claude_map():
    for cand in [
        os.path.join(ROOT_WS, "connectors/claude-code/map.lua"),
        os.path.join(os.getcwd(), "connectors/claude-code/map.lua"),
    ]:
        if os.path.exists(cand):
            return cand
    raise RuntimeError("connectors/claude-code/map.lua not found under workspace")


def pid_alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        pass
    # Exclude zombies (already dead, awaiting reaper).
    try:
        r = subprocess.run(["ps", "-o", "state=", "-p", str(pid)], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, timeout=5)
        st = r.stdout.strip()
        if st.startswith("Z"):
            return False
    except Exception:
        pass
    return True


def wait_until(pred, timeout_s, desc):
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if pred():
            return True
        time.sleep(0.05)
    ok = pred()
    if not ok:
        raise AssertionError("timed out waiting for: " + desc)
    return True


def sh_git(repo, args):
    cmd = ["git", "-c", "user.name=T", "-c", "user.email=t@t", "-c", "core.hooksPath=/dev/null"] + args
    r = subprocess.run(cmd, cwd=repo, env=clean_env(), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=30)
    assert r.returncode == 0, f"git {args} failed: {r.stderr}"


def make_fixture_root(tag):
    root = f"/tmp/bro-pty-{tag}-{os.getpid()}-{int(time.time()*1000)%100000}"
    os.makedirs(root, mode=0o700)
    os.chmod(root, 0o700)
    repo = os.path.join(root, "repo")
    os.makedirs(repo)
    sh_git(repo, ["init", "-q", "-b", "main", repo])
    with open(os.path.join(repo, "README.md"), "w") as f:
        f.write("base\n")
    sh_git(repo, ["add", "README.md"])
    sh_git(repo, ["commit", "-q", "-m", "init"])

    py = shutil.which("python3") or "/usr/bin/python3"
    script = os.path.join(root, "fake-worker")
    with open(script, "w") as f:
        f.write(f"#!{py}\n" + extract_fake_py())
    os.chmod(script, 0o755)

    cdir = os.path.join(root, "conn-fake-a")
    os.makedirs(cdir)
    with open(os.path.join(cdir, "connector.toml"), "w") as f:
        f.write(
            f'[connector]\nid = "fake-a"\nprogram = "{script}"\nspeaks = "jsonl"\n'
            'start = ["--jsonl"]\nresume = ["--jsonl", "--resume", "{session}"]\n'
            'tested = "1.0.0"\nenabled = true\n\n[account]\nfolder = ""\n'
            'status = ["--fake-status"]\n\n[env]\nFAKE_AGENT_ID = "fake-a"\n'
        )
    shutil.copyfile(find_claude_map(), os.path.join(cdir, "map.lua"))
    os.makedirs(os.path.join(root, "logs"), exist_ok=True)
    with open(os.path.join(root, "conn.txt"), "w") as f:
        f.write(cdir)
    with open(os.path.join(root, "agent.txt"), "w") as f:
        f.write("fake-a")
    return root


def read_crash_pairs(logdir):
    p = os.path.join(logdir, "crash-all-pids.log")
    if not os.path.exists(p):
        return []
    out = []
    for line in open(p).read().splitlines():
        parts = line.split()
        if len(parts) >= 2:
            out.append((int(parts[0]), int(parts[1])))
    return out


def scenario_sigkill_and_recover(bin_path):
    root = make_fixture_root("kill")
    sock_path = os.path.join(root, "s", "lead.sock")
    try:
        with open(os.path.join(root, "brief.txt"), "w") as f:
            f.write(f"MODE:crash-child\nLOGDIR: {os.path.join(root, 'logs')}\n")

        victim = subprocess.Popen(
            [bin_path, "host", root, "victim", "unused"],
            env=clean_env(), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        try:
            wait_until(lambda: os.path.exists(os.path.join(root, "victim-ready.flag")), 25, "victim ready flag")
            pairs = read_crash_pairs(os.path.join(root, "logs"))
            assert len(pairs) == 1, f"expected 1 attempt before kill, got {pairs}"
            wp1, sp1 = pairs[0]
            assert pid_alive(wp1) and pid_alive(sp1), "worker/sleep child not alive before SIGKILL"
            assert os.path.exists(sock_path), "socket should exist while host running"

            # HARD KILL the Bloodrun host process itself in the middle of a run.
            os.kill(victim.pid, signal.SIGKILL)
            victim.wait(timeout=10)
            assert victim.returncode == -9, f"expected SIGKILL return -9, got {victim.returncode}"

            # Children of the crashed host are still running as OS orphans.
            assert pid_alive(wp1), "orphan worker exited on its own; crash test not exercising orphans"
            assert pid_alive(sp1), "orphan grandchild exited on its own"
            # Socket file is left stale on disk by SIGKILL.
            assert os.path.exists(sock_path), "SIGKILLed server socket should remain stale on disk"

            # Start a fresh Bloodrun process on the SAME graph and socket dirs.
            rec = subprocess.Popen(
                [bin_path, "host", root, "recover", "unused"],
                env=clean_env(), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            )
            try:
                wait_until(lambda: os.path.exists(os.path.join(root, "offer.flag")), 20, "recover continue offer")
                offer_txt = open(os.path.join(root, "offer.flag")).read()
                assert "ct1" in offer_txt, f"offer summary should mention ct1: {offer_txt}"

                # Recovery must have stopped the crashed run's orphan processes
                # BEFORE any new attempt is started (offer was already shown).
                wait_until(lambda: not pid_alive(wp1) and not pid_alive(sp1), 10, "orphan worker and child killed by recovery")

                # Now allow task to finish and continue the run.
                open(os.path.join(root, "logs", "go-finish"), "w").write("go\n")
                open(os.path.join(root, "go.flag"), "w").write("go\n")
                rc_out, rc_err = rec.communicate(timeout=40)
                assert rec.returncode == 0, f"recover host exit {rec.returncode}: stderr={rc_err.decode(errors='replace')[:500]} out={rc_out.decode(errors='replace')[:500]}"

                res = open(os.path.join(root, "recover-result.txt")).read()
                assert "state=Done" in res and "attempt_seq=2" in res, f"unexpected recover result: {res}"
                assert "crash child finished cleanly by pid" in res

                all_pairs = read_crash_pairs(os.path.join(root, "logs"))
                assert len(all_pairs) == 2, f"expected exactly 2 attempts total after crash+recover, got {all_pairs}"
                for wp, sp in all_pairs:
                    assert not pid_alive(wp) and not pid_alive(sp), f"process from {wp},{sp} still alive after recover close"

                # No token leaked into saved graph or logs on disk: token format is
                # 32 hex; scan graph snapshot for worker_env/token fields instead.
                snap = open(os.path.join(root, "graph", "task-graph.json")).read()
                assert "BLOODRUN_TOKEN" not in snap
                assert os.path.exists(os.path.join(root, "graph", "task-graph.json"))
                assert not os.path.exists(sock_path), "clean close after recover must unlink socket"
                print("PASS real SIGKILL host mid-task -> orphans survived -> recover offer -> orphans killed -> task finished once (attempt 2) -> clean close")
            finally:
                if rec.poll() is None:
                    rec.kill()
                    rec.wait(timeout=5)
        finally:
            if victim.poll() is None:
                victim.kill()
                victim.wait(timeout=5)
            # Safety cleanup of any stray fixture sleep processes recorded.
            for wp, sp in read_crash_pairs(os.path.join(root, "logs")):
                for pid in (wp, sp):
                    try:
                        os.kill(pid, signal.SIGKILL)
                    except Exception:
                        pass
    finally:
        shutil.rmtree(root, ignore_errors=True)


def scenario_real_cli_subprocesses(bin_path):
    root = make_fixture_root("cli")
    try:
        r = subprocess.run(
            [bin_path, "host", root, "cli-host", bin_path],
            env=clean_env(), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=60,
        )
        chk_path = os.path.join(root, "cli-check.txt")
        chk = open(chk_path).read() if os.path.exists(chk_path) else "(missing cli-check.txt)"
        assert r.returncode == 0, f"cli-host exit {r.returncode}: {chk}\nstderr={r.stderr[:600]}"
        assert "START code=0" in chk, chk
        assert "LIST code=0" in chk and "cli1" in chk, chk
        low_chk = chk.lower()
        lead_line = [ln for ln in low_chk.splitlines() if ln.startswith("lead_done")][0]
        assert "ok=false" in lead_line and "code=0 " not in lead_line, chk
        assert "guide code=0 has_hint=true" in low_chk, chk
        assert "show code=0" in low_chk and "done" in chk.split("SHOW")[1], chk
        assert "cli1_done=true" in low_chk, chk
        assert "BLOODRUN_TOKEN" not in chk
        print("PASS real external CLI subprocesses (task start/list/done-refused/show/guide) against running LeadServer")
        print("CLI check transcript (sanitized by server):\n" + chk)
    finally:
        shutil.rmtree(root, ignore_errors=True)



def scenario_two_processes_lock_and_kernel_release(bin_path):
    root = make_fixture_root("lock2p")
    try:
        logdir = os.path.join(root, "logs")
        with open(os.path.join(root, "brief.txt"), "w") as f:
            f.write(f"MODE:crash-child\nLOGDIR: {logdir}\n")
        victim = subprocess.Popen(
            [bin_path, "host", root, "victim", "unused"],
            env=clean_env(), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        try:
            wait_until(lambda: os.path.exists(os.path.join(root, "victim-ready.flag")), 25, "lock victim ready")
            pairs = read_crash_pairs(logdir)
            assert len(pairs) == 1
            wp1, sp1 = pairs[0]
            assert pid_alive(victim.pid) and pid_alive(wp1) and pid_alive(sp1)
            sock_path = os.path.join(root, "s", "lead.sock")
            assert os.path.exists(sock_path)

            # SECOND Bloodrun process on SAME graph_dir with sock_dir "":
            # must run without agents, say so in one line, touch nothing of victim.
            r2 = subprocess.run(
                [bin_path, "host", root, "second", "unused"],
                env=clean_env(), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=30,
            )
            sec_txt = open(os.path.join(root, "second-result.txt")).read() if os.path.exists(os.path.join(root, "second-result.txt")) else ""
            assert r2.returncode == 0, f"second host exit {r2.returncode}: {sec_txt} err={r2.stderr[:400]}"
            low = sec_txt.lower()
            assert "agents_enabled=false" in low and "line_count=1" in low and "other_line=true" in low and "intruder_absent=true" in low, sec_txt

            assert pid_alive(victim.pid) and pid_alive(wp1) and pid_alive(sp1), "second Bloodrun disturbed first's workers"
            assert os.path.exists(sock_path), "second Bloodrun touched first's socket"
            snap = json.loads(open(os.path.join(root, "graph", "task-graph.json")).read())
            ids = [t["id"] for t in snap["tasks"]]
            assert "second-intruder" not in ids, ids

            # SIGKILL first process -> kernel must free the graph lock immediately.
            os.kill(victim.pid, signal.SIGKILL)
            victim.wait(timeout=10)
            assert victim.returncode == -9

            rec = subprocess.Popen(
                [bin_path, "host", root, "recover", "unused"],
                env=clean_env(), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            )
            try:
                wait_until(lambda: os.path.exists(os.path.join(root, "offer.flag")), 20, "offer after SIGKILL (lock freed by kernel)")
                # Orphans (worker + sleep child) verified by pid+start stamp and killed before continue.
                wait_until(lambda: not pid_alive(wp1) and not pid_alive(sp1), 10, "verified orphans killed")
                open(os.path.join(logdir, "go-finish"), "w").write("go\n")
                open(os.path.join(root, "go.flag"), "w").write("go\n")
                rc_out, rc_err = rec.communicate(timeout=40)
                assert rec.returncode == 0, f"recover failed {rec.returncode}: {rc_err.decode(errors='replace')[:500]}"
                res = open(os.path.join(root, "recover-result.txt")).read()
                assert "state=Done" in res and "attempt_seq=2" in res, res
                print("PASS two Bloodrun processes on one graph_dir: 2nd has no agents + one-line notice, 1st untouched; SIGKILL frees lock via kernel; orphans verified & killed; attempt 2 Done")
            finally:
                if rec.poll() is None:
                    rec.kill()
                    rec.wait(timeout=5)
        finally:
            if victim.poll() is None:
                victim.kill()
                victim.wait(timeout=5)
            for wp, sp in read_crash_pairs(logdir):
                for pid in (wp, sp):
                    try:
                        os.kill(pid, signal.SIGKILL)
                    except Exception:
                        pass
    finally:
        shutil.rmtree(root, ignore_errors=True)


def scenario_agents_tool_standalone(bin_path):
    root = make_fixture_root("toolhost")
    try:
        r = subprocess.run(
            [bin_path, "host", root, "tool-host", "unused"],
            env=clean_env(), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=60,
        )
        res_path = os.path.join(root, "tool-host-result.txt")
        res = open(res_path).read() if os.path.exists(res_path) else "(missing)"
        assert r.returncode == 0, f"tool-host exit {r.returncode}: {res} err={r.stderr[:600]}"
        low = res.lower()
        for want in ["start_ok=true", "done_forbidden=true", "task_done=true", "closed=true", "schema_ok=true"]:
            assert want in low, res
        print("PASS standalone `agents` tool in builtin-lead host: in-memory Lead requests, limits enforced, no token in shell")
    finally:
        shutil.rmtree(root, ignore_errors=True)


def main():
    tmp = tempfile.mkdtemp(prefix="bro-orch-build-")
    try:
        bin_path = sys.argv[2] if len(sys.argv) > 2 and os.path.exists(sys.argv[2]) else build_host(tmp)
        print("Using orch host binary:", bin_path)
        scenario_sigkill_and_recover(bin_path)
        scenario_two_processes_lock_and_kernel_release(bin_path)
        scenario_agents_tool_standalone(bin_path)
        scenario_real_cli_subprocesses(bin_path)
        print("ALL ORCH PROCESS TESTS PASSED")
        return 0
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
