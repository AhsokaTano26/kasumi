"""The bundled evaluator must run independently of any deployed configuration."""

import json
import socket
import sys

from kasumi.cli import qq_features
from kasumi.config import QQ, HistoryOptions, Memory, Observer, Settings
from kasumi.management import evaluate


def test_evaluator_in_isolation(tmp_path, monkeypatch, capsys):
    def disabled(*args, **kwargs):
        raise AssertionError("network access during local evaluation")

    monkeypatch.setattr(socket.socket, "connect", disabled)
    monkeypatch.setattr(socket, "getaddrinfo", disabled)
    monkeypatch.setenv("KASUMI_HOME", str(tmp_path / "never-used"))
    monkeypatch.chdir(tmp_path)
    (tmp_path / "kasumi.toml").write_text("invalid file on purpose")
    monkeypatch.setattr(sys, "argv", ["evaluate", "--json"])
    assert evaluate.main() == 0
    report = json.loads(capsys.readouterr().out)
    assert report["checks"] >= 30 and report["failures"] == []
    a, b = report["literal"], report["assisted"]
    assert a["found"] < b["found"] == b["expected"] == b["returned"] == 10
    assert sorted(p.name for p in tmp_path.iterdir()) == ["kasumi.toml"]
    monkeypatch.setattr(
        evaluate, "evaluate", lambda: evaluate.Report(checks=1, failures=["撤销依据"])
    )
    monkeypatch.setattr(sys, "argv", ["evaluate"])
    assert evaluate.main() == 1
    assert "未通过 · 撤销依据" in capsys.readouterr().out


def test_check_only_reports_effective_feature_gates():
    cfg = Settings(
        qq=QQ(app_id="12", full_groups=["private-xyz"]),
        history=HistoryOptions(
            record_all=True,
            profiles=True,
            model_search_groups=["private-xyz", "private-abc"],
            import_review_groups=["private-xyz", "private-abc", "private-xyz"],
        ),
        memory=Memory(observer=Observer(groups=["private-xyz"], budget_usd=1)),
    )
    banner = qq_features(cfg)
    assert "本地近义检索 开" in banner and "旧记录补整理授权 1 个群" in banner
    assert "private-" not in banner and "$0.15" in banner
    cfg.memory.observer.budget_usd = 0
    assert "旧记录补整理" not in qq_features(cfg)
    assert "本地近义检索 开" in qq_features(cfg)
    cfg.memory.observer.groups.clear()
    assert "本地近义检索 关" in qq_features(cfg)
