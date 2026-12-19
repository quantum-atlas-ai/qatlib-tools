"""Run the suite's autouse fixture with an occupied pool outside pytest."""

import os
from pathlib import Path
import shutil
import subprocess
import sys

from qatlib.env.pool import Pool


def test_pytest_isolates_builds_from_inherited_pools(tmp_path):
    host = tmp_path / "host"
    home = host / "home"
    qatlib_home = host / "qatlib"
    state = host / "state"
    cache = host / "cache"
    ledgers = {}
    for path in (home / ".qatlib/state/pool", home / ".cache/qatlib-env/pool",
                 qatlib_home / "state/pool", state / "qatlib-env/pool", cache / "qatlib-env/pool"):
        pool = Pool(state_dir=path, budget_mib=2048, budget_cpu=1)
        lease = pool.acquire(2048, 1, owner="outer test process")
        assert lease.pid == os.getpid()
        ledgers[pool.ledger] = pool.ledger.read_bytes()

    probe = tmp_path / "probe"
    probe.mkdir()
    shutil.copyfile(Path(__file__).with_name("conftest.py"), probe / "conftest.py")
    (probe / "test_build.py").write_text('''\
import os
from pathlib import Path

from qatlib.env.pool import Pool
from qatlib.env.workspace import _pool_scope, cache_directory
from qatlib.locations import pool_paths


def test_default_pool(tmp_path_factory):
    assert Path.home().parent == tmp_path_factory.getbasetemp()
    assert not (os.environ.keys() & {
        "XDG_STATE_HOME", "XDG_CACHE_HOME", "XDG_CONFIG_HOME", "QATLIB_HOME",
        "QATLIB_POOL_BUDGET_MIB", "QATLAS_POOL_CPU", "QATLIB_POOL_WAIT_TIMEOUT",
        "QATLIB_STATE_DIR", "QATLIB_CACHE_DIR", "QATLIB_MEMORY_BUDGET", "QATLIB_CPU_BUDGET",
    })
    pool_path = Path.home() / ".qatlib/state/pool"
    assert pool_paths()[2] == pool_path
    assert cache_directory(Path.cwd(), os.environ) == Path.home() / ".cache/lake"
    with _pool_scope(dict(os.environ), building=True) as verify_lease:
        verify_lease()
        assert Pool().status(read_only=True)["used_mib"] == 4096
    assert Pool().status(read_only=True)["leases"] == []
''', encoding="utf-8")

    env = {**os.environ, "HOME": str(home), "USERPROFILE": str(home), "QATLIB_HOME": str(qatlib_home),
           "XDG_STATE_HOME": str(state), "XDG_CACHE_HOME": str(cache), "XDG_CONFIG_HOME": str(host / "config"),
           "QATLIB_STATE_DIR": str(state), "QATLIB_CACHE_DIR": str(cache), "QATLIB_CPU_BUDGET": "1",
           "QATLIB_MEMORY_BUDGET": "2048", "QATLIB_POOL_BUDGET_MIB": "2048", "QATLAS_POOL_CPU": "1",
           "QATLIB_POOL_WAIT_TIMEOUT": "300", "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src")}
    result = subprocess.run([sys.executable, "-m", "pytest", "-q", "--basetemp", "pytest-tmp", "test_build.py"],
                            cwd=probe, env=env,
                            capture_output=True, text=True, encoding="utf-8", timeout=30)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "1 passed" in result.stdout
    assert all(path.read_bytes() == contents for path, contents in ledgers.items())
