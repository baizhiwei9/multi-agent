"""库注册层：一个 YAML 一个库，始终只挂两个工具。"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from multi_agent.integrations import library_registry as reg  # noqa: E402


FAKE_LIB = '''
"""假库：python kind。"""
def catalog(**kw):
    return {"ok": True, "datasets": [
        {"name": "px.daily", "title": "价格日线", "params": {"code": "标的"}},
    ]}

def query(dataset, code="", tail=2, **kw):
    return {"ok": True, "dataset": dataset, "as_of": "20261201",
            "rows": [[code or "X", i] for i in range(tail)]}
'''

FAKE_CLI = '''
import json, sys
action = sys.argv[1] if len(sys.argv) > 1 else "catalog"
params = json.loads(sys.stdin.read() or "{}")
if action == "catalog":
    print(json.dumps({"ok": True, "datasets": [{"name": "inv", "title": "库存"}]}))
else:
    print(json.dumps({"ok": True, "dataset": params.get("dataset"), "rows": [["2026-11", 42]]}))
'''


@pytest.fixture()
def libs(tmp_path: Path):
    d = tmp_path / "libraries"
    d.mkdir()
    (tmp_path / "fake_lib.py").write_text(FAKE_LIB, encoding="utf-8")
    (tmp_path / "fake_cli.py").write_text(FAKE_CLI, encoding="utf-8")
    (d / "fake.yaml").write_text(
        f"name: fake\ntitle: 假中文库\nkind: python\nentry: {tmp_path / 'fake_lib.py'}\n",
        encoding="utf-8")
    (d / "cmdb.yaml").write_text(
        f"name: cmdb\ntitle: 命令行库\nkind: cmd\n"
        f"entry: {sys.executable} {tmp_path / 'fake_cli.py'} {{action}}\n",
        encoding="utf-8")
    return d


def test_load_specs_reads_all_yaml(libs):
    specs = reg.load_specs(str(libs))
    assert sorted(specs) == ["cmdb", "fake"]
    assert specs["fake"].kind == "python"
    assert specs["cmdb"].kind == "cmd"


def test_catalog_merges_every_library(libs):
    res = reg.catalog(config_dir=str(libs))
    assert res["ok"] and res["n"] == 2
    assert {r["library"] for r in res["datasets"]} == {"fake", "cmdb"}


def test_query_routes_by_library(libs):
    py = reg.query("fake", "px.daily", config_dir=str(libs), code="801010", tail=2)
    assert py["ok"] and py["rows"] == [["801010", 0], ["801010", 1]]
    assert py["as_of"] == "20261201"
    sh = reg.query("cmdb", "inv", config_dir=str(libs))
    assert sh["ok"] and sh["rows"] == [["2026-11", 42]]


def test_unknown_library_and_missing_dataset(libs):
    bad = reg.query("nope", "x", config_dir=str(libs))
    assert bad["ok"] is False and bad["error"] == "unknown_library"
    assert bad["available"] == ["cmdb", "fake"]
    miss = reg.query("fake", "", config_dir=str(libs))
    assert miss["ok"] is False and miss["error"] == "missing_params"


def test_register_all_exposes_exactly_two_actions(libs):
    class RT:
        def __init__(self):
            self.handlers = {}

        def add_handler(self, cap, action, fn):
            self.handlers[(cap, action)] = fn

    rt = RT()
    mapping = reg.register_all(rt, config_dir=str(libs))
    assert mapping == {"fake": "python", "cmdb": "cmd"}
    assert sorted(rt.handlers) == [("lib", "catalog"), ("lib", "query")]
    assert rt.handlers[("lib", "catalog")]({}, None)["n"] == 2
    got = rt.handlers[("lib", "query")]({"library": "fake", "dataset": "px.daily", "tail": 1}, None)
    assert got["ok"] and got["rows"] == [["X", 0]]


def test_bad_config_fails_at_startup(tmp_path: Path):
    d1 = tmp_path / "bad_entry"
    d1.mkdir()
    (d1 / "x.yaml").write_text("name: x\nkind: python\nentry: /no/such/file.py\n", encoding="utf-8")
    with pytest.raises(FileNotFoundError):
        reg.load_specs(str(d1))

    d2 = tmp_path / "bad_kind"
    d2.mkdir()
    (d2 / "y.yaml").write_text("name: y\nkind: grpc\nentry: x\n", encoding="utf-8")
    with pytest.raises(ValueError):
        reg.load_specs(str(d2))


def test_mini_yaml_fallback_parses_config():
    text = """
# 注释
name: demo   # 行尾注释
title: "带 # 号 的标题"
kind: python
entry:
  - ${DEMO_API}
  - ./demo.py
actions: [catalog, query]
"""
    data = reg.mini_yaml(text)
    assert data["name"] == "demo"
    assert data["title"] == "带 # 号 的标题"
    assert data["entry"][1] == "./demo.py"
    assert data["actions"] == ["catalog", "query"]


def test_mini_yaml_http_entry_is_scalar():
    """``http://host:port/path`` 是标量，不能因为含冒号被拆成 map。"""
    data = reg.mini_yaml("name: h\nkind: http\nentry:\n  - http://127.0.0.1:8800/lib\n")
    assert data["entry"] == ["http://127.0.0.1:8800/lib"]


def test_mini_yaml_list_map_still_parsed():
    data = reg.mini_yaml("items:\n  - name: a\n    v: 1\n")
    assert data["items"] == [{"name": "a", "v": 1}]


def test_mini_yaml_unset_env_expands_empty(monkeypatch):
    """README：未设置的 ``${VAR}`` 视为空、自动跳过下一条（而不是留字面量）。"""
    monkeypatch.delenv("DEMO_API", raising=False)
    data = reg.mini_yaml("entry:\n  - ${DEMO_API}\n  - ./demo.py\n")
    assert data["entry"] == ["", "./demo.py"]


def test_mini_yaml_set_env_expands(monkeypatch):
    monkeypatch.setenv("DEMO_ROOT", "/opt/demo")
    assert reg.mini_yaml("entry: ${DEMO_ROOT}/api.py\n")["entry"] == "/opt/demo/api.py"

# ─────────────────────────────── 按需挂载：没配置就跳过，配错仍启动即失败
class _RT:
    def __init__(self):
        self.handlers = {}

    def add_handler(self, cap, action, fn):
        self.handlers[(cap, action)] = fn


def test_register_if_configured_skips_when_dir_missing(tmp_path: Path):
    rt = _RT()
    assert reg.register_if_configured(rt, config_dir=str(tmp_path / "nope")) == {}
    assert rt.handlers == {}


def test_register_if_configured_skips_when_no_yaml(tmp_path: Path):
    d = tmp_path / "empty"
    d.mkdir()
    rt = _RT()
    assert reg.register_if_configured(rt, config_dir=str(d)) == {}
    assert rt.handlers == {}


def test_register_if_configured_mounts_when_present(libs):
    rt = _RT()
    mapping = reg.register_if_configured(rt, config_dir=str(libs))
    assert mapping == {"fake": "python", "cmdb": "cmd"}
    assert sorted(rt.handlers) == [("lib", "catalog"), ("lib", "query")]
    assert rt.handlers[("lib", "catalog")]({}, None)["n"] == 2


def test_register_if_configured_honours_env(monkeypatch, libs):
    monkeypatch.setenv(reg.ENV_CONFIG_DIR, str(libs))
    rt = _RT()
    assert reg.register_if_configured(rt) == {"fake": "python", "cmdb": "cmd"}


def test_register_if_configured_skips_uninstalled_python_lib(tmp_path: Path):
    """可选库（DataHub 没装在本机）→ 跳过，不拖垮启动。"""
    d = tmp_path / "opt"
    d.mkdir()
    (d / "x.yaml").write_text("name: x\nkind: python\nentry: /no/such/file.py\n", encoding="utf-8")
    rt = _RT()
    assert reg.register_if_configured(rt, config_dir=str(d)) == {}
    assert rt.handlers == {}


def test_register_if_configured_bad_structure_still_raises(tmp_path: Path):
    d = tmp_path / "bad"
    d.mkdir()
    (d / "y.yaml").write_text("name: y\nkind: grpc\nentry: x\n", encoding="utf-8")
    with pytest.raises(ValueError):
        reg.register_if_configured(_RT(), config_dir=str(d))


def test_load_yaml_expands_env_on_both_paths(tmp_path: Path, monkeypatch):
    """装了 PyYAML 的机器也要展开 ``${VAR}``（#85 只修了 mini_yaml 兜底路径）。"""
    monkeypatch.setenv("DEMO_API", "/opt/demo/api.py")
    f = tmp_path / "d.yaml"
    f.write_text("name: d\nkind: python\nentry:\n  - ${DEMO_API}\n  - ./x.py\n", encoding="utf-8")
    assert reg.load_yaml(f)["entry"] == ["/opt/demo/api.py", "./x.py"]
