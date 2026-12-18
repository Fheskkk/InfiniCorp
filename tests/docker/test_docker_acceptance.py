""" 真实 Docker 全链路验收；默认测试层不收集，仅在 docker 层执行。"""

import asyncio
import json
import os
import sys
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[2]


@pytest.mark.docker
async def test_real_docker_create_rebuild_and_update_chain(tmp_path):
    """ 真实容器完成建项目、真实页面、删除重建、固定地址恢复与原地部署新版本。"""
    env = dict(os.environ)
    env.pop("INFINICORP_DISABLE_DOCKER", None)
    env["INFINICORP_DATA_ROOT"] = str(tmp_path / "global-data")
    process = await asyncio.create_subprocess_exec(
        sys.executable, str(ROOT / "scripts" / "docker_acceptance_smoke.py"),
        cwd=str(ROOT), env=env,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
    )
    try:
        output, _ = await asyncio.wait_for(process.communicate(), timeout=240)
    except asyncio.TimeoutError:
        process.kill()
        await process.wait()
        raise
    text = output.decode("utf-8")
    assert process.returncode == 0, text
    start = text.find('{\n  "result"')
    assert start >= 0, text
    result, _ = json.JSONDecoder().raw_decode(text[start:])
    assert result["result"] == "passed"
    assert result["first_version"] == 1
    assert result["updated_version"] == 2
    assert "真实 Docker" in result["container"]
