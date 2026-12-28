"""加载恢复用的旧角形生成模块字节码。"""
from __future__ import annotations

import importlib.machinery
import importlib.util
import sys
from pathlib import Path


def load_legacy(module_name: str, filename: str):
    path = Path(__file__).with_name("_legacy") / filename
    loader = importlib.machinery.SourcelessFileLoader(module_name, str(path))
    spec = importlib.util.spec_from_loader(module_name, loader)
    if spec is None:
        raise ImportError(f"无法加载角形生成模块：{filename}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    loader.exec_module(module)
    return module
