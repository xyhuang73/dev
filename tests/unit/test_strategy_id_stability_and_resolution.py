from __future__ import annotations

import unittest
from unittest.mock import patch

from InnerStrategy.inner_registry import build_registry_dict
from quant.strategy.registry import get_strategy_spec, list_strategy_specs


class StrategyIdStabilityAndResolutionTests(unittest.TestCase):
    def test_official_strategy_ids_are_explicit_and_stable(self) -> None:
        specs = list_strategy_specs()
        self.assertEqual([spec.strategy_id for spec in specs], ["S000001", "S000002", "S000003", "S000004", "S000005", "S000006", "S000007", "ES000007", "ES000008"])
        self.assertEqual(get_strategy_spec("S000001").class_name, "QixingaozhaoEtfRotationStrategy")
        self.assertEqual(get_strategy_spec("S000002").class_name, "StratifiedLongShortSharpeEqualWeightStrategy")

    def test_registry_build_does_not_number_strategies_from_file_scan(self) -> None:
        with patch("InnerStrategy.inner_registry._parse_strategy_classes", side_effect=AssertionError("不应扫描策略类编号")):
            registry = build_registry_dict()

        self.assertEqual([row["id"] for row in registry["strategies"]], ["S000001", "S000002", "S000003", "S000004", "S000005", "S000006", "S000007", "ES000007", "ES000008"])

    def test_numbered_modules_exist_and_resolve_old_config_keys(self):
        import ast
        from pathlib import Path
        from InnerStrategy.inner_registry import resolve_strategy_key
        directory = Path(__file__).resolve().parents[2] / 'InnerStrategy' / 'strategies'
        for spec in list_strategy_specs():
            self.assertTrue(spec.module.startswith(spec.strategy_id + '_'))
            module = ast.parse((directory / f'{spec.module}.py').read_text(encoding='utf-8-sig'))
            self.assertIn(spec.class_name, [n.name for n in ast.walk(module) if isinstance(n, ast.ClassDef)])
            self.assertEqual(resolve_strategy_key(spec.module), spec.strategy_id)
        self.assertEqual(resolve_strategy_key('slope_filtered_breakout_strategy'), 'S000006')
        self.assertEqual(resolve_strategy_key('quant.strategy.small_cap_timing'), 'ES000008')

    def test_parameter_schema_rejects_unknown_parameters(self) -> None:
        schema = get_strategy_spec("S000001").parameter_schema
        with self.assertRaisesRegex(ValueError, "未知策略参数"):
            schema.validate({"unknown_switch": True})


if __name__ == "__main__":
    unittest.main()

