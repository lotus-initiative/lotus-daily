import importlib.util
import sys
import types
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "send_test_toot.py"


def _load_script():
    spec = importlib.util.spec_from_file_location("send_test_toot", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_import_and_run_without_yes_never_posts(monkeypatch, capsys) -> None:
    tooted: list[str] = []

    class _FakeMastodon:
        def __init__(self, **_: object) -> None:
            pass

        def toot(self, text: str) -> None:
            tooted.append(text)

    monkeypatch.setitem(sys.modules, "mastodon", types.SimpleNamespace(Mastodon=_FakeMastodon))
    module = _load_script()  # importing must not post
    assert tooted == []

    assert module.main([]) == 1
    assert tooted == []
    assert "--yes" in capsys.readouterr().err

    assert module.main(["--yes"]) == 0
    assert len(tooted) == 1


def test_no_root_level_test_toot_script() -> None:
    assert not (SCRIPT.parents[1] / "test_toot.py").exists()
