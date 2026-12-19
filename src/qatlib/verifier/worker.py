"""Serve one verification slot using a locally installed, isolated verification image."""
import argparse
import json
from pathlib import Path
import re
import subprocess
import threading
import time
import uuid

from .queue import Queue


def verify(job, image, *, timeout, memory_mib, consumer=None):
    """Run the trusted image in a disposable sandbox without passing database or gateway credentials."""
    name = "qatlib-verify-" + uuid.uuid4().hex
    command = ["docker", "run", "--rm", "--pull", "never", "--name", name, "--init",
               "--network", "none", "--read-only", "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
               "--user", "65532:65532", "--cpus", "1", "--memory", f"{memory_mib}m",
               "--memory-swap", f"{memory_mib}m", "--pids-limit", "192", "--log-driver", "none",
               "--tmpfs", "/tmp:rw,nodev,nosuid,size=128m,mode=1777",
               "--tmpfs", "/work:rw,nodev,nosuid,size=512m,mode=1777", "--workdir", "/work",
               "--env", "HOME=/tmp", "--env", "LAKE_CACHE_DIR=/tmp/lake-cache",
               "--env", "LEAN_NUM_THREADS=1", "--interactive", "--entrypoint", "timeout",
               image, "--kill-after=5s", str(timeout), "python3", "-I", "-m", "qatlib.verifier.submission"]
    if consumer is not None:
        command[2:2] = ["--mount", f"type=bind,source={consumer},target=/assigned/Target.lean,readonly"]
    payload = {key: job[key] for key in ("id", "revision", "digest", "files")}
    tail = bytearray()
    with subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT) as proc:
        def read_output():
            while block := proc.stdout.read(8192):
                tail.extend(block)
                del tail[:-8192]

        # Drain output even if a proof emits a large diagnostic.
        reader = threading.Thread(target=read_output)
        reader.start()
        def send_input():
            try:
                with proc.stdin:
                    proc.stdin.write(json.dumps(payload).encode())
            except BrokenPipeError:
                pass

        writer = threading.Thread(target=send_input)
        writer.start()
        try:
            rc = proc.wait(timeout=timeout + 20)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait()
                subprocess.run(["docker", "rm", "--force", name], stdout=subprocess.DEVNULL,
                               stderr=subprocess.DEVNULL, timeout=10, check=False)
            writer.join()
            reader.join()
    state = {0: "passed", 1: "failed"}.get(rc, "error")
    return state, {"digest": job["digest"], "image": image, "exit_code": rc, "assigned_consumer": consumer is not None,
                   "diagnostic": tail.decode("utf-8", errors="replace")}


def work_once(queue, revision, image, *, timeout, memory_mib, consumers=None):
    job = queue.claim(revision=revision, lease_seconds=timeout + 60)
    if job is None:
        return False
    try:
        consumer = None
        if consumers is not None:
            consumer = consumers / (job["digest"] + ".lean")
            if consumer.is_symlink() or not consumer.is_file():
                raise FileNotFoundError("missing trusted consumer for the submitted digest")
        state, result = verify(job, image, timeout=timeout, memory_mib=memory_mib, consumer=consumer)
    except (OSError, subprocess.SubprocessError) as error:
        state, result = "error", {"error": str(error), "image": image}
    queue.finish(job["id"], job["lease"], state, result)
    return True


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", type=Path, required=True)
    parser.add_argument("--revision", required=True, help="full public Git commit")
    parser.add_argument("--image", required=True, help="locally installed image ID or repository@sha256 digest")
    parser.add_argument("--timeout", type=int, default=300, metavar="SECONDS")
    parser.add_argument("--memory-mib", type=int, default=3072)
    parser.add_argument("--consumers", type=Path, help="require a trusted <source-digest>.lean file for every job")
    parser.add_argument("--once", action="store_true", help="take at most one queued job and exit")
    args = parser.parse_args()
    if not re.fullmatch(r"[0-9a-f]{40}", args.revision):
        parser.error("expected a full public Git SHA")
    if not re.fullmatch(r"(?:[a-z0-9][a-z0-9./:_-]*@)?sha256:[0-9a-f]{64}", args.image):
        parser.error("use an immutable image digest")
    if not 0 < args.timeout <= 86340 or args.memory_mib < 64:
        parser.error("invalid execution budget")
    if args.consumers:
        args.consumers = args.consumers.resolve()
        if not args.consumers.is_dir() or "," in str(args.consumers):
            parser.error("expected a trusted consumer directory suitable for a Docker bind mount")
    pinned = subprocess.check_output(["docker", "image", "inspect", "--format",
        '{{ index .Config.Labels "org.opencontainers.image.revision" }}', args.image], text=True).strip()
    if pinned != args.revision:
        parser.error("installed image revision does not match the queue revision")
    queue = Queue(args.database)
    while True:
        took_job = work_once(queue, args.revision, args.image, timeout=args.timeout,
                             memory_mib=args.memory_mib, consumers=args.consumers)
        if args.once:
            return
        if not took_job:
            time.sleep(1)


if __name__ == "__main__":
    main()
