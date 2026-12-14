"""Black-box acceptance specs for `bf.yaml` parsing, environment precedence, durations, and cron."""

from __future__ import annotations

import json
from pathlib import Path

import allure
import pytest
from tests.acceptance.harness import BfCli, py_run, write_bf_yaml, write_text

pytestmark = allure.feature("Config")


@allure.story("Safe YAML 1.2 parsing")
class TestSafeYamlParsing:
    @allure.severity(allure.severity_level.CRITICAL)
    @allure.title("YAML anchors and aliases are rejected in bf.yaml")
    def test_yaml_alias_rejected(self, bf_cli: BfCli, fresh_brain: Path) -> None:
        """`bf.yaml` MUST parse strictly as YAML 1.2 without anchors or aliases."""
        write_text(
            fresh_brain,
            "bf.yaml",
            "version: 21\nname: &base demo\ntimezone: UTC\nenv:\n  DUP: *base\n",
        )

        with allure.step("Validate bf.yaml containing YAML anchor and alias"):
            res = bf_cli.run("check", brain=fresh_brain)

        assert res.returncode == 1
        payload = res.json()
        assert payload["ok"] is False
        assert any("anchor" in p.lower() or "alias" in p.lower() or "yaml" in p.lower() for p in payload["problems"])

    @allure.title("YAML 1.2 keeps scalar '{value}' as string rather than boolean")
    @pytest.mark.parametrize("value", ["on", "off", "no"])
    def test_yaml_12_scalars_stay_strings(self, bf_cli: BfCli, fresh_brain: Path, value: str) -> None:
        """YAML 1.1 sexagesimal/boolean pitfalls (`on`/`off`/`no`) MUST remain strings under YAML 1.2."""
        write_bf_yaml(fresh_brain, f"env:\n  FLAG: {value}\n", name=value)
        assert bf_cli.ok_json("check", brain=fresh_brain)["ok"] is True


@allure.story("Explicit environment precedence")
class TestEnvironmentPrecedence:
    @allure.severity(allure.severity_level.CRITICAL)
    @allure.title("Unallowlisted .env secrets are withheld while allowlisted keys follow 5-tier precedence")
    def test_env_precedence_and_secret_isolation(self, bf_cli: BfCli, fresh_brain: Path) -> None:
        """Loop environments MUST enforce least-privilege `.env` loading and 5-tier precedence.

        - `.env` (`0600`) exposes only keys explicitly named in `env_from:`.
        - Per-loop `env:` overrides top-level `env:`; `env_from:` overrides loop `env:`.
        - Setting an `env:` key to `""` unsets an inherited host variable.
        """
        allure.dynamic.parameter("withheld_secret", "synth-dot-env-secret-999", mode=allure.parameter_mode.MASKED)
        write_text(fresh_brain, ".env", "MODE=from-dotenv\nWITHHELD_KEY=synth-dot-env-secret-999\n", mode=0o600)
        script = (
            "import json, os; "
            "print(json.dumps({'id': 'env-1', 'title': 'Env check', "
            "'text': json.dumps({'mode': os.environ.get('MODE'), 'top': os.environ.get('TOP_VAR'), "
            "'loop': os.environ.get('LOOP_VAR'), 'unset': os.environ.get('UNSET_ME'), "
            "'withheld': os.environ.get('WITHHELD_KEY'), 'brain': os.environ.get('BF_BRAIN')})}))"
        )
        write_bf_yaml(
            fresh_brain,
            "env:\n  TOP_VAR: top-val\n  LOOP_VAR: from-top\n  UNSET_ME: ''\n"
            f"loops:\n  probe:\n    run: {py_run(script)}\n"
            "    env:\n      LOOP_VAR: from-loop\n      MODE: from-loop\n    env_from: [MODE]\n    ingest: upsert\n",
        )

        with allure.step("Run loop with host overrides and private .env"):
            bf_cli.ok("run", "probe", brain=fresh_brain, env={"MODE": "from-host", "UNSET_ME": "inherited"})

        rec = bf_cli.ok_json("read", "probe:env-1", brain=fresh_brain)["record"]
        observed = json.loads(rec["text"])
        assert (observed["mode"], observed["top"], observed["loop"], observed["unset"], observed["withheld"]) == (
            "from-dotenv",
            "top-val",
            "from-loop",
            None,
            None,
        )
        assert Path(observed["brain"]).resolve() == fresh_brain.resolve()

    @allure.severity(allure.severity_level.CRITICAL)
    @allure.title(
        "Named pool env_from inherits onto pooled loops, leaves unpooled loops isolated, and blocks unsafe keys"
    )
    def test_pool_env_from_inheritance_and_blocked_keys(self, bf_cli: BfCli, fresh_brain: Path) -> None:
        """`concurrency.<pool>.env_from` MUST inherit onto loops with `pool: <name>`, union with loop `env_from:`, and reject blocked keys."""
        allure.dynamic.parameter("pool_secret", "synth-pool-secret-777", mode=allure.parameter_mode.MASKED)
        write_text(
            fresh_brain,
            ".env",
            "POOL_TOKEN=synth-pool-secret-777\nLOOP_TOKEN=synth-loop-secret-888\nDEFAULT_TOKEN=synth-def-999\n",
            mode=0o600,
        )
        script = (
            "import json, os, sys; "
            "print(f\"tok={os.environ.get('POOL_TOKEN', '')}\", file=sys.stderr); "
            "print(json.dumps({'id': 'p1', 'title': 'Pool env', 'text': json.dumps("
            "{'pool': os.environ.get('POOL_TOKEN'), 'loop': os.environ.get('LOOP_TOKEN'), "
            "'default': os.environ.get('DEFAULT_TOKEN')})}))"
        )
        write_bf_yaml(
            fresh_brain,
            "concurrency:\n"
            "  default: { workers: 4, env_from: [DEFAULT_TOKEN] }\n"
            "  shared: { workers: 2, env_from: [POOL_TOKEN] }\n"
            "loops:\n"
            "  pooled:\n"
            "    pool: shared\n"
            f"    run: {py_run(script)}\n"
            "    env_from: [LOOP_TOKEN]\n"
            "    ingest: upsert\n"
            "  unpooled:\n"
            f"    run: {py_run(script)}\n"
            "    ingest: upsert\n",
        )

        with allure.step("Verify bf check --strict passes and run pooled vs unpooled loops"):
            assert bf_cli.ok_json("check", "--strict", brain=fresh_brain)["ok"] is True
            bf_cli.ok("run", "pooled", "unpooled", brain=fresh_brain)

        pooled_obs = json.loads(bf_cli.ok_json("read", "pooled:p1", brain=fresh_brain)["record"]["text"])
        unpooled_obs = json.loads(bf_cli.ok_json("read", "unpooled:p1", brain=fresh_brain)["record"]["text"])
        assert pooled_obs == {
            "pool": "synth-pool-secret-777",
            "loop": "synth-loop-secret-888",
            "default": None,
        }
        assert unpooled_obs == {"pool": None, "loop": None, "default": None}

        logs_out = bf_cli.ok_json("logs", "pooled", brain=fresh_brain)
        assert "synth-pool-secret-777" not in json.dumps(logs_out)

        with allure.step("Reject blocked environment variables in concurrency.<pool>.env_from"):
            for blocked in ("PATH", "BF_CUSTOM", "UV_CACHE_DIR"):
                write_bf_yaml(fresh_brain, f"concurrency:\n  shared:\n    env_from: [{blocked}]\n")
                res = bf_cli.run("check", brain=fresh_brain)
                assert res.returncode == 1
                assert res.json()["ok"] is False


@allure.story("Explicit duration units and 5-field cron")
class TestDurationsAndCron:
    @allure.title("Invalid duration '{expr}' on {field} is rejected")
    @pytest.mark.parametrize(("field", "expr"), [("timeout", "300"), ("timeout", "0s"), ("when", "60")])
    def test_invalid_duration_rejected(self, bf_cli: BfCli, fresh_brain: Path, field: str, expr: str) -> None:
        """Durations MUST carry explicit units, and `0`/`0s` is allowed only on `overlap:`."""
        write_bf_yaml(fresh_brain, f"loops:\n  worker:\n    run: [python3, -c, pass]\n    {field}: {expr}\n")
        assert bf_cli.run("check", brain=fresh_brain).returncode == 1

    @allure.title("Explicit duration units, zero overlap, 5-field cron, and @macro pass validation")
    def test_valid_durations_and_cron_accepted(self, bf_cli: BfCli, fresh_brain: Path) -> None:
        """Explicit duration units (`s`/`m`/`h`/`d`), `overlap: 0s`, 5-field cron, and `@daily` MUST pass."""
        write_bf_yaml(
            fresh_brain,
            "concurrency:\n  default: { workers: 4, timeout: 10m }\n  agents: { workers: 2, timeout: 15m }\n"
            "sources:\n  ext-usage:\n    description: External telemetry.\n    search: exclude\n"
            "loops:\n  worker:\n    pool: agents\n    run: [python3, -c, pass]\n"
            "    window: { backfill: 7d, overlap: 0s }\n    when: ['30m', '15 9 * * mon-fri', '@daily']\n",
        )
        assert bf_cli.ok_json("check", "--strict", brain=fresh_brain)["ok"] is True
