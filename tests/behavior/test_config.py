"""配置·启动·版本号 —— 钉事实

全部离线：不碰 Docker daemon、不发网络请求、不调 LLM。
两条手段贯穿全文件：
 1. 扫源码（AST/正则）做**集合相等**断言 —— 环境变量清单与依赖锁法；
 2. 子进程起干净解释器 —— 因为 INFINICORP_DATA_ROOT 这类变量是**导入期**求值的，
 在当前测试进程里改它们本来就不该生效（那正是该测试要验证的内容）。
注意 tests/conftest.py 在 import backend 之前就设好了 5 个环境变量，
所以本文件里"默认值"一律从代码/子进程读，不看当前进程的 os.environ。
"""
import ast
import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parent.parent.parent
BACKEND = ROOT / "backend"

# 代码真实读取的全部环境变量
LIVE_VARS = {
    "INFINICORP_DATA_ROOT",
    "INFINICORP_DISABLE_DOCKER",
    "INFINICORP_DISABLE_LLM",
    "INFINICORP_DAILY_CALL_LIMIT",
    "INFINICORP_PROJECT_ID",
    "INFINICORP_PROJECT_IMAGE",
    "INFINICORP_PROJECT_RUNTIME",
    "INFINICORP_PROJECT_SERVICE_INPROCESS",
    "INFINICORP_HOST_API",
    "INFINICORP_CONFIG_PATH",
    "HOST",
    "PORT",
    "LLM_API_KEY",
    "LLM_API_BASE",
    "LLM_MODEL",
}
# ─── 源码扫描辅助 ────────────────────────────────────────

def _backend_py_files():
    return sorted(BACKEND.rglob("*.py"))

def env_reads():
    """{变量名: [(相对路径, 行号, 所在函数 qualname 或 None, 是否在 __main__ 保护块里)]}

    认三种写法：os.getenv("X") / os.environ["X"] / _truthy("X")（env_flags 的包装）。
    `os.environ` 整体展开（tools.py:708 的 {**os.environ}）不算读某个变量。
    """
    found: dict[str, list] = {}
    for path in _backend_py_files():
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            for child in ast.iter_child_nodes(node):
                setattr(child, "_parent", node)
        rel = str(path.relative_to(ROOT))

        def note(name, node):
            found.setdefault(name, []).append(
                (rel, node.lineno, _enclosing_func(node), _in_main_guard(node))
            )

        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                f = node.func
                if isinstance(f, ast.Attribute) and f.attr == "getenv" and node.args:
                    first = node.args[0]
                    if isinstance(first, ast.Constant) and isinstance(first.value, str):
                        note(first.value, node)
                elif isinstance(f, ast.Name) and f.id == "_truthy" and node.args:
                    first = node.args[0]
                    if isinstance(first, ast.Constant) and isinstance(first.value, str):
                        note(first.value, node)
            elif isinstance(node, ast.Subscript):
                base, idx = node.value, node.slice
                if (
                    isinstance(base, ast.Attribute)
                    and base.attr == "environ"
                    and isinstance(base.value, ast.Name)
                    and base.value.id == "os"
                    and isinstance(idx, ast.Constant)
                    and isinstance(idx.value, str)
                ):
                    note(idx.value, node)
    return found

def _enclosing_func(node):
    """最近的函数节点 qualname（类.方法），模块顶层则 None"""
    qual = []
    cur = getattr(node, "_parent", None)
    while cur is not None:
        if isinstance(cur, (ast.FunctionDef, ast.AsyncFunctionDef)):
            qual.insert(0, cur.name)
        elif isinstance(cur, ast.ClassDef):
            qual.insert(0, cur.name)
        cur = getattr(cur, "_parent", None)
    return ".".join(qual) or None

def _in_main_guard(node):
    """是否在 `if __name__ == "__main__":` 块里"""
    cur = getattr(node, "_parent", None)
    while cur is not None:
        if isinstance(cur, ast.If) and isinstance(cur.test, ast.Compare):
            left = cur.test.left
            if isinstance(left, ast.Name) and left.id == "__name__":
                return True
        cur = getattr(cur, "_parent", None)
    return False

def hook_fn(source: str, name: str):
    """取 main.py 里的钩子函数 AST 节点"""
    return next(n for n in ast.parse(source).body
                if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == name)

def code_lines(source: str, name: str, class_name: str | None = None) -> list[str]:
    """按 AST 取出某个函数的源码行（去掉缩进、空行与整行注释），用来钉这段代码逐行长什么样"""
    tree = ast.parse(source)
    body = tree.body
    if class_name:
        body = next(n.body for n in tree.body if isinstance(n, ast.ClassDef) and n.name == class_name)
    fn = next(n for n in body
              if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == name)
    lines = source.splitlines()[fn.lineno - 1:fn.end_lineno]
    out = []
    for line in lines:
        text = line.strip()
        if text and not text.startswith("#"):
            out.append(text)
    return out

def statements(fn) -> list[str]:
    """函数体逐句 unparse，丢掉 docstring —— 用来钉钩子里到底写了哪几行"""
    return [
        ast.unparse(s) for s in fn.body
        if not (isinstance(s, ast.Expr) and isinstance(s.value, ast.Constant)
                and isinstance(s.value.value, str))
    ]

def backend_files_containing(token: str):
    return sorted(
        str(p.relative_to(ROOT)) for p in _backend_py_files() if token in p.read_text(encoding="utf-8")
    )

def env_example_keys(text: str):
    """.env.example 里**出现过的**键（含被注释掉的说明行）"""
    return set(re.findall(r"^\s*#?\s*([A-Z][A-Z0-9_]*)=", text, re.M))

def env_example_active_keys(text: str):
    """.env.example 里未被注释、复制即生效的键"""
    return set(re.findall(r"^([A-Z][A-Z0-9_]*)=", text, re.M))

def json_line(res):
    """从子进程 stdout 里取探针打印的那行 JSON（启动/关闭钩子自己也会往 stdout 打东西）"""
    return next(line for line in res.stdout.splitlines() if line.startswith("JSON"))[4:]

def run_python(code: str, env_extra=None, drop=(), timeout=120):
    """在仓库根起一个子进程跑 code，返回 CompletedProcess"""
    env = dict(os.environ)
    for k in drop:
        env.pop(k, None)
    env.update(env_extra or {})
    return subprocess.run(
        [sys.executable, "-c", code],
        cwd=str(ROOT), env=env, capture_output=True, text=True, timeout=timeout,
    )

# ─── 配置入口 ─────────────────────────────────────

# ─── 变量全集 / 与 .env.example 的差 ───────────────

# ─── 读取时机 ─────────────────────────────────────

# ─── DATA_ROOT 导入期冻结 ──────────────────────────

def test_data_root_is_frozen_after_import(tmp_path, monkeypatch):
    """进程内后设 INFINICORP_DATA_ROOT 无效，路径 helper 仍指向导入期那一份"""
    from backend.db import database as db_mod

    frozen = db_mod.DATA_ROOT
    assert frozen == Path(os.environ["INFINICORP_DATA_ROOT"]), "conftest 的前置条件变了"
    assert db_mod.DB_PATH == frozen / "projects.db"
    assert db_mod.PROJECTS_DIR == frozen / "projects"
    assert db_mod.GLOBAL_KNOWLEDGE_DIR == frozen / "global_knowledge"

    late = tmp_path / "晚了一步"
    monkeypatch.setenv("INFINICORP_DATA_ROOT", str(late))
    assert db_mod.DATA_ROOT == frozen
    assert db_mod.get_project_dir("p") == frozen / "projects" / "p"
    assert str(late) not in str(db_mod.get_project_sandbox_dir("p"))
    assert db_mod.get_project_memory_dir("p") == frozen / "projects" / "p" / "project_memory"

# ─── 默认值与未设后果 ──────────────────────────────

def test_default_data_root_lives_outside_the_repo(tmp_path):
    """不设变量时默认是 ~/infinicorp_data（仓库外），代码就是唯一事实"""
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    res = run_python(
        "import json, os; from pathlib import Path;"
        "from backend.db import database as d;"
        "print(json.dumps({'root': str(d.DATA_ROOT), 'home': str(Path.home()),"
        " 'repo': 'infinicorp_data'}))",
        drop=["INFINICORP_DATA_ROOT"],
        env_extra={"HOME": str(fake_home)},
    )
    assert res.returncode == 0, res.stderr
    out = json.loads(res.stdout.strip().splitlines()[-1])
    assert Path(out["root"]) == fake_home / "infinicorp_data"
    assert Path(out["root"]) != ROOT / "data", "默认数据目录应在仓库外"
    assert str(ROOT) not in out["root"]

    # 目录不在导入期创建（是启动钩子建的，）
    assert not (fake_home / "infinicorp_data").exists()

def test_importing_the_app_without_any_key_is_fine(tmp_path):
    """两个 key 都清掉后 `import backend.main` 仍成功 ⇒ 缺密钥推迟到启动项目"""
    res = run_python(
        "import backend.main as m; print(type(m.app).__name__)",
        drop=["LLM_API_KEY", "OPENAI_API_KEY"],
        env_extra={
            "INFINICORP_DATA_ROOT": str(tmp_path),
            "INFINICORP_DISABLE_DOCKER": "1",
        },
        timeout=180,
    )
    assert res.returncode == 0, res.stderr
    assert res.stdout.strip().splitlines()[-1] == "FastAPI"

def test_non_numeric_port_breaks_startup(tmp_path):
    """PORT 非数字时 int 直接抛 ValueError，main.py:78 是崩溃点"""
    res = run_python(
        "import runpy; runpy.run_module('backend.main', run_name='__main__')",
        env_extra={
            "PORT": "not-a-number",
            "INFINICORP_DATA_ROOT": str(tmp_path),
            "INFINICORP_DISABLE_DOCKER": "1",
        },
        timeout=180,
    )
    assert res.returncode == 1
    assert "ValueError" in res.stderr
    assert 'invalid literal for int() with base 10' in res.stderr
    assert 'port = int(os.getenv("PORT", "8800"))' in res.stderr, res.stderr

# ─── 唯一布尔开关 ─────────────────────────────────

# ─── / 死变量与 or-getenv 反模式 ────────────

# ─── 启动路径 ─────────────────────────────────────

@pytest.mark.integration
def test_python_m_backend_main_actually_binds_the_host_and_port_it_reads(tmp_path):
    """入口①实测 —— HOST/PORT 变成监听地址，/api/health 应答，进程可被杀干净"""
    probe = "\n".join((
        "import json, os, signal, socket, subprocess, sys, time, urllib.request",
        "s = socket.socket(); s.bind(('127.0.0.1', 0)); port = s.getsockname()[1]; s.close()",
        "env = dict(os.environ, HOST='127.0.0.1', PORT=str(port), LLM_API_KEY='')",
        "p = subprocess.Popen([sys.executable, '-m', 'backend.main'], env=env,"
        " stdout=subprocess.DEVNULL, stderr=subprocess.STDOUT, start_new_session=True)",
        "body = None",
        "deadline = time.time() + 30",
        "while time.time() < deadline:",
        "    if p.poll() is not None:",
        "        break",
        "    try:",
        "        with urllib.request.urlopen('http://127.0.0.1:%d/api/health' % port, timeout=1) as r:",
        "            body = json.loads(r.read().decode())",
        "        break",
        "    except Exception:",
        "        time.sleep(0.3)",
        "os.killpg(os.getpgid(p.pid), signal.SIGKILL)",
        "p.wait()",
        "print('JSON' + json.dumps({'port': port, 'body': body, 'rc': p.returncode}), flush=True)",
    ))
    res = run_python(
        probe,
        env_extra={
            "INFINICORP_DATA_ROOT": str(tmp_path),
            "INFINICORP_DISABLE_DOCKER": "1",
            "LLM_API_KEY": "probe-key-not-used",
        },
        timeout=90,
    )
    assert res.returncode == 0, res.stderr
    out = json.loads(json_line(res))
    assert out["body"] == {"status": "ok", "active_runtimes": 0}, out
    assert out["rc"] < 0, "进程没被 killpg 收干净"
    assert (tmp_path / "projects.db").is_file(), "启动钩子应在这个数据目录里建库"

# ─── 启动钩子 ────────────────────────────────────

def test_startup_effects_are_current_data_dirs_tables_and_agents(tmp_path):
    """真跑一遍 lifespan 的实际产物 —— 顶层只有当前数据条目、14 张表，没有旧迁移标记和 companies"""
    probe = "\n".join((
        "import asyncio, json, os, pathlib",
        "import backend.main as m",
        "async def run():",
        "    async with m.app.router.lifespan_context(m.app):",
        "        from backend.db import database as d",
        "        cur = await d._db.execute(\"SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'\")",
        "        rows = await cur.fetchall()",
        "        tables = sorted(r['name'] for r in rows)",
        "        cur = await d._db.execute('SELECT COUNT(*) AS n FROM agents')",
        "        agents = (await cur.fetchone())['n']",
        "        dirs = sorted(p.name for p in pathlib.Path(os.environ['INFINICORP_DATA_ROOT']).iterdir())",
        "        print('JSON' + json.dumps({'tables': tables, 'agents': agents, 'top_dirs': dirs}), flush=True)",
        "asyncio.run(run())",
    ))
    res = run_python(
        probe,
        env_extra={
            "INFINICORP_DATA_ROOT": str(tmp_path),
            "INFINICORP_DISABLE_DOCKER": "1",
            "LLM_API_KEY": "probe-key-not-used",
        },
        timeout=180,
    )
    assert res.returncode == 0, res.stderr
    out = json.loads(json_line(res))
    assert out["tables"] == [
        "activity_log", "agent_executions", "agent_prompt_versions", "agents",
        "blackboard_entries", "conversations", "memories",
        "project_budgets", "project_positions", "projects", "skills", "task_attempts",
        "tasks", "tool_calls",
    ], out["tables"]
    assert len(out["tables"]) == 14
    assert "companies" not in out["tables"]
    assert out["agents"] == 11, "启动钩子播种 10 个模板 + 1 个创造者"
    assert out["top_dirs"] == ["global_knowledge", "projects", "projects.db"]
    assert (tmp_path / "global_knowledge" / "skills").is_dir()
    assert (tmp_path / "global_knowledge" / "memories").is_dir()
    assert not (tmp_path / "companies").exists()

@pytest.mark.integration
def test_seeding_only_runs_when_the_pool_is_empty(tmp_path):
    """播种仅当 agents 为空；第二次跑 lifespan 不会补种到 20（11 = 10 模板 + 1 创造者）"""
    probe = "\n".join((
        "import asyncio, json",
        "import backend.main as m",
        "async def run():",
        "    async with m.app.router.lifespan_context(m.app):",
        "        from backend.db import database as d",
        "        from backend.core.talent_pool import get_talent_pool",
        "        pool = await get_talent_pool()",
        "        reseed = await pool.seed_templates_if_empty()",
        "        cur = await d._db.execute('SELECT COUNT(*) AS n FROM agents')",
        "        row = await cur.fetchone()",
        "        print('JSON' + json.dumps({'reseed': reseed, 'n': row['n']}), flush=True)",
        "asyncio.run(run())",
    ))
    res = run_python(
        probe,
        env_extra={
            "INFINICORP_DATA_ROOT": str(tmp_path),
            "INFINICORP_DISABLE_DOCKER": "1",
            "LLM_API_KEY": "probe-key-not-used",
        },
        timeout=180,
    )
    assert res.returncode == 0, res.stderr
    out = json.loads(json_line(res))
    assert out["reseed"] == 0, "库非空时又播了一次"
    assert out["n"] == 11

    from backend.core.agent_templates import AGENT_TEMPLATES

    assert len(AGENT_TEMPLATES) == 10
    assert len({t["card_front"]["title"] for t in AGENT_TEMPLATES}) == 6

# ─── 关闭钩子 ────────────────────────────────────

@pytest.mark.integration
def test_backend_main_exits_with_or_without_the_shutdown_hook(tmp_path):
    """跑完 shutdown_event 干净退出；修复后**只跑 startup** 的那一组也退得掉了 —— 全局单例还开着、线程还活着，收尾钩子替它放线"""
    probe = "\n".join((
        "import asyncio, os, backend.main as m",
        "from backend.db import database as d",
        "async def run():",
        "    await m.startup_event()",
        "    thread = d._db._connection._thread",
        "    print('daemon=%s' % thread.daemon, flush=True)",
        "    if os.environ['PROBE_SHUTDOWN'] == '1':",
        "        await m.shutdown_event()",
        "    print('db_none=%s alive=%s' % (d._db is None, thread.is_alive()), flush=True)",
        "    print('MAIN-EXIT', flush=True)",
        "asyncio.run(run())",
    ))
    env = {
        "INFINICORP_DATA_ROOT": str(tmp_path),
        "INFINICORP_DISABLE_DOCKER": "1",
        "LLM_API_KEY": "probe-key-not-used",
    }
    closed = run_python(probe, env_extra={**env, "PROBE_SHUTDOWN": "1"}, timeout=180)
    assert closed.returncode == 0, f"rc={closed.returncode}\n{closed.stdout}\n{closed.stderr}"
    assert "daemon=False" in closed.stdout, closed.stdout
    assert "db_none=True alive=False" in closed.stdout, closed.stdout

    # 修前这一组必然挂死（timeout=8 ⇒ TimeoutExpired），修复后它成了契约：
    # 绕过 lifespan 的入口不再需要自己 await close_db()。
    leaked = run_python(probe, env_extra={**env, "PROBE_SHUTDOWN": "0"}, timeout=180)
    assert leaked.returncode == 0, f"rc={leaked.returncode}\n{leaked.stdout}\n{leaked.stderr}"
    assert "db_none=False alive=True" in leaked.stdout, leaked.stdout
    assert "MAIN-EXIT" in leaked.stdout

# ─── / 版本 ──────────────────────────────

# ─── 依赖锁法 ───────────────────────────────────

# ─── 沙箱镜像与不可配置的配额 ────────────────────

def _install_block(dockerfile: str, marker: str):
    """取出 `pip install ... \\` / `npm install -g ... \\` 续行块里的包名"""
    lines = dockerfile.splitlines()
    start = next(i for i, line in enumerate(lines) if marker in line)
    pkgs, i = [], start
    while True:
        line = lines[i].rstrip()
        chunk = line.split(marker, 1)[1] if i == start else line
        for token in re.split(r"[\\\s]+", chunk):
            t = token.strip()
            if t and not t.startswith("-") and t not in ("and", "RUN"):
                pkgs.append(t)
        if not line.endswith("\\"):
            break
        i += 1
    return pkgs

# ─── 镜像与禁用开关 ──────────────────────────────

