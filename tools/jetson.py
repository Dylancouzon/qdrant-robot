#!/usr/bin/env python3
"""The one Mac-to-Jetson workflow: deploy a release, run a named job on it, collect results.

    tools/jetson.py deploy                     copy the source as releases/<hash>, build its venv
    tools/jetson.py run NAME [--wait] -- ARGS  run python ARGS as unit qr-NAME in the release
    tools/jetson.py collect                    copy shared/results/ into bench/results/
    tools/jetson.py rollback                   point `current` back at `previous`
    tools/jetson.py mic [DEVICE]               stream a Mac microphone to the robot
"""
import argparse
import contextlib
import hashlib
import os
import re
import select
import shlex
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
HOST = "robot"
BASE = "/home/qdrant/qdrant-robot"
GPU_LOCK = f"{BASE}/shared/gpu.lock"  # every job that loads models holds it (tools/jetson.py run)
# Lead bookkeeping and reference material never ship to the robot.
FACES = ROOT / "eval/faces/scenes"  # team-photo scenes for M3 replays, never in git
NOT_SHIPPED = ("STATE.md", "DECISIONS.md", "CLAUDE.md", "research/", "reviews/", "gates/",
               "bench/results/", "refs/", ".claude/")


def sh(*cmd: str, **kw) -> str:
    return subprocess.run(cmd, cwd=ROOT, check=True, capture_output=True, text=True,
                          **kw).stdout.strip()


def remote(script: str, check: bool = True) -> int:
    """Run a bash script on the robot, streaming its output."""
    # Pass the view secret on stdin, never in SSH/systemd command arguments or logs.
    if token := os.environ.get("ROBOT_VIEW_TOKEN"):
        script = f"export ROBOT_VIEW_TOKEN={shlex.quote(token)}\n" + script
    here = Path(BASE).is_dir()  # on the Jetson itself, as the on-robot monitor runs it
    return subprocess.run(["bash", "-se"] if here else ["ssh", HOST, "bash -se"], input=script,
                          text=True, check=check).returncode


def shipped() -> list[str]:
    files = sh("git", "ls-files", "--cached", "--others", "--exclude-standard").splitlines()
    return sorted(f for f in files if not f.startswith(NOT_SHIPPED) and (ROOT / f).is_file())


def digest(files: list[str], root: Path = ROOT) -> str:
    """Release ID: a hash over the paths and contents of the shipped files."""
    h = hashlib.sha256()
    for f in files:
        h.update(f.encode() + b"\0" + (root / f).read_bytes() + b"\0")
    return h.hexdigest()[:12]


def release_id(source: str, scenes: str) -> str:
    """The source digest alone, or with the face-scene digest folded in when scenes ship."""
    return hashlib.sha256((source + scenes).encode()).hexdigest()[:12] if scenes else source


def deploy() -> None:
    files = shipped()
    # Private face scenes (gitignored, D42): one set per content hash in shared/, never
    # overwritten; the release ID covers them, so a rolled-back release replays its own set.
    scenes = digest(sorted(str(f.relative_to(ROOT)) for f in FACES.rglob("*") if f.is_file())
                    ) if FACES.is_dir() else ""
    release = release_id(digest(files), scenes)
    lock = digest(["pyproject.toml", "uv.lock"])
    rel = f"{BASE}/releases/{release}"
    sh("ssh", HOST, f"mkdir -p {rel}")
    sh("rsync", "-a", "--files-from=-", ".", f"{HOST}:{rel}/", input="\n".join(files))
    if scenes:
        sh("ssh", HOST, f"mkdir -p {BASE}/shared/faces/{scenes}/scenes")
        sh("rsync", "-a", f"{FACES}/", f"{HOST}:{BASE}/shared/faces/{scenes}/scenes/")
    # One venv per dependency set; system site-packages expose the apt TensorRT bindings.
    remote(f"""set -euo pipefail
export PATH=$HOME/.local/bin:/usr/local/cuda/bin:$PATH
cd {rel}
venv={BASE}/shared/venvs/{lock}
[ -x $venv/bin/python ] || uv venv -q --python /usr/bin/python3.12 --system-site-packages $venv
UV_PROJECT_ENVIRONMENT=$venv uv sync -q --frozen --no-install-project
ln -sfn $venv .venv
[ -n "{scenes}" ] && ln -sfn {BASE}/shared/faces/{scenes} eval/faces
{{ echo "release {release}"; cat /etc/nv_tegra_release | head -1; uname -r
   nvcc --version | tail -2; dpkg-query -W 'tensorrt' 'libcudnn9-cuda-13' 'cuda-toolkit-13-2'
   uv pip freeze --python $venv/bin/python; }} > ENV.txt 2>&1
cd {BASE}
[ "$(readlink current || true)" = releases/{release} ] || {{
  [ -L current ] && ln -sfn "$(readlink current)" previous; ln -sfn releases/{release} current; }}
sudo systemctl try-restart robot-monitor 2>/dev/null || true  # the on-robot page follows `current`
echo deployed {release}""")


def run(name: str, cmd: list[str], wait: bool) -> int:
    """Run CMD as a transient unit qr-NAME with tegrastats logged next to its results."""
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]*", name):
        raise SystemExit(f"job name must be lowercase letters, digits, and dashes: {name!r}")
    unit = f"qr-{name}"
    job = shlex.join(cmd)
    # One tegrastats log per run; a result file records its name (ROBOT_TEGRASTATS) so the
    # two pair up. One heavy job at a time: two model stacks exhaust the 8 GB (GPU_LOCK).
    # The logger starts inside the lock, so it never records another job's wait or load.
    locked = (f"tegrastats --interval 1000 --logfile $ROBOT_SHARED/results/$ROBOT_TEGRASTATS "
              f"& t=$!; .venv/bin/python -u {job}; rc=$?; kill $t; exit $rc")
    body = f"flock {GPU_LOCK} bash -c {shlex.quote(locked)}"
    flags = "--wait --pipe" if wait else "--no-block"
    view_env = ("--preserve-env=ROBOT_VIEW_TOKEN" if os.environ.get("ROBOT_VIEW_TOKEN") else "")
    view_flag = "--setenv=ROBOT_VIEW_TOKEN" if view_env else ""
    return remote(f"""set -eu
mkdir -p {BASE}/shared/results {BASE}/shared/models
rel=$(readlink -f {BASE}/current)  # resolved once: a concurrent deploy cannot split provenance
sudo systemctl reset-failed {unit} 2>/dev/null || true
sudo {view_env} systemd-run {view_flag} --unit={unit} {flags} --collect --uid=qdrant --gid=qdrant \\
  --working-directory="$rel" --setenv=HOME=/home/qdrant \\
  --setenv=ROBOT_SHARED={BASE}/shared --setenv=PYTHONUNBUFFERED=1 \\
  --setenv=ROBOT_RELEASE="$(basename "$rel")" \\
  --setenv=ROBOT_TEGRASTATS={name}-$(date +%Y%m%d-%H%M%S).tegrastats \\
  -p StartLimitBurst=3 bash -c {shlex.quote(body)}
{'' if wait else f'echo "started {unit}; logs: journalctl -u {unit}"'}""", check=False)


def collect() -> None:
    (ROOT / "bench/results").mkdir(parents=True, exist_ok=True)
    sh("rsync", "-a", f"{HOST}:{BASE}/shared/results/", "bench/results/")


def rollback() -> None:
    """Strip answer-derived vectors with the current release first: an older release deletes
    only answer payloads (D210). The store is locked while the robot runs, so this stops."""
    strip = "from robot.memory import Memory; Memory().drop_exchange_vectors()"
    remote(f"cd {BASE}/current && ROBOT_SHARED={BASE}/shared .venv/bin/python -c '{strip}' && "
           f"cd {BASE} && ln -sfn \"$(readlink previous)\" current && readlink current")


def mic(device: str) -> None:
    """Stream a Mac microphone to the robot's network microphone (robot/audio.py NET_MIC)
    through SSH until Ctrl-C. Restarts when the robot restarts, the link drops, or the capture
    stalls: avfoundation once stopped delivering after two minutes while staying open."""
    capture = ["ffmpeg", "-loglevel", "error", "-f", "avfoundation", "-i", f":{device}",
               "-ac", "1", "-ar", "16000", "-f", "s16le", "-"]
    forward = ["ssh", "-o", "ServerAliveInterval=5", "-o", "ServerAliveCountMax=2", HOST,
               "exec bash -c 'exec 3<>/dev/tcp/127.0.0.1/8766 && exec cat >&3'"]
    while True:
        # A robot restart breaks the pipe mid-write or when Popen closes stdin on exit.
        with (contextlib.suppress(BrokenPipeError),
              subprocess.Popen(capture, stdout=subprocess.PIPE) as ff,
              subprocess.Popen(forward, stdin=subprocess.PIPE) as link):
            print(f"{time.strftime('%H:%M:%S')} streaming {device!r} to the robot", flush=True)
            try:
                # A live capture delivers every few milliseconds; 2 s of nothing is a stall.
                while (select.select([ff.stdout], [], [], 2)[0] and
                       (data := os.read(ff.stdout.fileno(), 6400))):
                    link.stdin.write(data)
                    link.stdin.flush()
            finally:
                ff.kill()
                link.kill()
        print(f"{time.strftime('%H:%M:%S')} capture stalled or robot unreachable; restarting",
              flush=True)
        time.sleep(1)


def selftest(tmp: Path) -> None:
    (tmp / "a").write_text("1")
    first = digest(["a"], tmp)
    (tmp / "a").write_text("2")
    assert digest(["a"], tmp) != first, "content change must change the release ID"
    assert release_id(first, "") == first, "without scenes the ID is the source digest"
    assert len({release_id(first, ""), release_id(first, "s1"), release_id(first, "s2")}) == 3, \
        "changed scenes change the release ID"
    assert not any(f.startswith(NOT_SHIPPED) for f in shipped())
    print("selftest ok")


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = p.add_subparsers(dest="cmd", required=True)
    for c in ("deploy", "collect", "rollback", "selftest"):
        sub.add_parser(c)
    r = sub.add_parser("run")
    r.add_argument("name")
    r.add_argument("--wait", action="store_true", help="stream output and wait for the exit code")
    r.add_argument("job", nargs="+", help="after --: script.py args")
    m = sub.add_parser("mic")
    m.add_argument("device", nargs="?", default="Wireless Microphone",
                   help="macOS input name, as `ffmpeg -f avfoundation -list_devices true -i ''`")
    a = p.parse_args()
    if a.cmd == "run":
        sys.exit(run(a.name, a.job, a.wait))
    if a.cmd == "mic":
        with contextlib.suppress(KeyboardInterrupt):
            mic(a.device)
        sys.exit(0)
    if a.cmd == "selftest":
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            selftest(Path(d))
        sys.exit(0)
    {"deploy": deploy, "collect": collect, "rollback": rollback}[a.cmd]()
