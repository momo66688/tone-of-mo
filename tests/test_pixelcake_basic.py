import unittest

try:
    from pixelcake_basic import basic_args
except ModuleNotFoundError:
    basic_args = None


class BasicControls(unittest.TestCase):
    def setUp(self):
        self.preset = {"adjustments": dict(exposure_ev=2, wb_temp_shift=50, contrast=0,
                                           wb_tint_shift=-5, saturation=0, vignette=0,
                                           highlights=0, shadows=0)}

    def test_exposure_and_relative_temperature_go_to_named_cli_flags(self):
        self.assertIsNotNone(basic_args, "basic_args implementation missing")
        args = basic_args(self.preset)
        self.assertEqual(dict(zip(args[::2], args[1::2])), {
            "--exposure": "2", "--temperature": "50", "--tint": "-5", "--contrast": "0",
            "--saturation": "0", "--vignette": "0"})

    def test_invalid_or_unsupported_adjustment_is_rejected_before_launch(self):
        self.assertIsNotNone(basic_args, "basic_args implementation missing")
        for name, value in [("highlights", 1), ("shadows", -1), ("wb_temp_shift", 5000),
                            ("exposure_ev", float("nan")), ("contrast", True), ("other", 1)]:
            with self.subTest(name=name), self.assertRaises(ValueError):
                basic_args({"adjustments": dict(self.preset["adjustments"], **{name: value})})
        del self.preset["adjustments"]["contrast"]
        with self.assertRaises(ValueError):
            basic_args(self.preset)
