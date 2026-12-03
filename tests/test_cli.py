from pathlib import Path

import httpx
import pytest
from conftest import ENV
from dry_run_example import dry_run_lines

from netsuite_shopify_sync.cli import main, run
from netsuite_shopify_sync.config import REQUIRED
from netsuite_shopify_sync.state import load_state


def run_command(clients, command, dry_run=False):
    lines = []
    state = load_state(clients.config.sync_state_path)
    code = run(command, clients, state, dry_run, log=lines.append)
    return code, lines


def test_missing_config_exits_2_and_names_vars(monkeypatch, capsys):
    for name in REQUIRED:
        monkeypatch.delenv(name, raising=False)
    assert main(["orders"]) == 2
    err = capsys.readouterr().err
    assert "NETSUITE_ACCOUNT_ID" in err
    assert "SHOPIFY_LOCATION_ID" in err


def test_corrupt_state_file_exits_2(monkeypatch, tmp_path, capsys):
    state_path = tmp_path / "state.json"
    state_path.write_text("{")
    for name, value in {**ENV, "SYNC_STATE_PATH": str(state_path)}.items():
        monkeypatch.setenv(name, value)
    assert main(["orders"]) == 2
    assert "not valid JSON" in capsys.readouterr().err


def test_bad_since_is_a_usage_error():
    with pytest.raises(SystemExit) as exc:
        main(["orders", "--since", "last tuesday"])
    assert exc.value.code == 2


def test_all_runs_orders_then_fulfillments_then_inventory_and_exits_1_on_failure(clients):
    code, lines = run_command(clients, "all")
    assert code == 1  # order #1005 has an unknown SKU
    summaries = [line.split(":")[0] for line in lines if line.startswith("summary")]
    assert summaries == ["summary orders", "summary fulfillments", "summary inventory"]


def test_clean_run_exits_0(clients, fake_shopify):
    del fake_shopify.order_pages[1][1]
    code, _ = run_command(clients, "all")
    assert code == 0


def test_dry_run_all_writes_nothing(clients, fake_netsuite, fake_shopify):
    code, lines = run_command(clients, "all", dry_run=True)
    assert fake_netsuite.writes == []
    assert fake_shopify.writes == []
    assert not Path(clients.config.sync_state_path).exists()
    assert sum(line.startswith("DRY-RUN create") for line in lines) == 3


def test_readme_worked_example_matches_real_output():
    readme = (Path(__file__).parent.parent / "README.md").read_text()
    example = readme.split("## Worked example", 1)[1].split("```text\n", 1)[1].split("```", 1)[0]
    assert example.splitlines() == dry_run_lines()


def test_failed_read_stops_step_not_run(clients, fake_shopify, fake_netsuite):
    fake_shopify.queued = [httpx.Response(401, json={"errors": "Invalid API key"})]
    code, lines = run_command(clients, "all")
    assert code == 1
    assert any(line.startswith("FAILED step orders: GET") for line in lines)
    assert any(line.startswith("summary inventory") for line in lines)
