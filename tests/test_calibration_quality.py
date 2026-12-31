import unittest

from issue_planner.contract import ContractError
from tests.calibration_quality import assess
from test_contract import proposal


class CalibrationQualityTests(unittest.TestCase):
    def test_requires_real_locations_and_integration_order(self):
        result = proposal()
        with self.assertRaisesRegex(ContractError, "implementation and test paths"):
            assess(result)
        result["slices"][0]["paths"] = ["src/click/formatting.py", "tests/test_formatting.py"]
        assess(result)
        result["slices"][1]["depends_on"].clear()
        with self.assertRaisesRegex(ContractError, "missing its prerequisite"):
            assess(result)
