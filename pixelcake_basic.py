"""Translate the v1/v1.1 basic adjustments to the measured PixelCake v0.2.2 CLI."""

import math

# Flag and inclusive bounds from the installed CLI's --help.
CONTROLS = {
    "exposure_ev": ("--exposure", -5, 5),
    "contrast": ("--contrast", -100, 100),
    "saturation": ("--saturation", -100, 100),
    "wb_temp_shift": ("--temperature", -100, 100),
    "wb_tint_shift": ("--tint", -100, 100),
    "vignette": ("--vignette", 0, 100),
}


def basic_args(preset):
    """Reject values this backend cannot apply rather than quietly dropping them."""
    adjustments = preset.get("adjustments")
    if not isinstance(adjustments, dict):
        raise ValueError("Missing adjustments")
    keys = set(adjustments)
    if set(CONTROLS) - keys or keys - (set(CONTROLS) | {"highlights", "shadows"}):
        raise ValueError("Missing or unknown basic adjustment")
    for name in ("highlights", "shadows"):
        value = adjustments.get(name, 0)
        if type(value) not in (int, float) or value != 0:
            raise ValueError(f"PixelCake v0.2.2 supports only neutral {name}")
    args = []
    for name, (flag, minimum, maximum) in CONTROLS.items():
        value = adjustments[name]
        if type(value) not in (int, float) or not minimum <= value <= maximum or not math.isfinite(value):
            raise ValueError(f"Out-of-range {name}: {value!r}")
        args.extend((flag, str(value)))
    return args
