# -*- coding: utf-8 -*-
"""pytest 入口：运行 /workspace/verify/acceptance.py 的全套夹具验收。

用法（仓库依赖装在 /tmp/venv 时）：
  /tmp/venv/bin/python -m pytest /workspace/verify/test_acceptance.py -v
"""
import acceptance


def test_full_scenario_campaign():
    failures = acceptance.run_campaign()
    assert not failures, "验收格存在不符项:\n" + "\n".join(failures)
