"""Adapter for an open-weights time-series model, behind the optional extra "forecast".

    uv sync --extra forecast
    uv run python -m predict.backtest --forecaster chronos

The extra brings torch and transformers: about 0.8 GB on disk on macOS arm64, where I installed it.
On Linux the default torch wheel also brings the CUDA libraries, about 3 GB of wheels to download
according to the sizes in uv.lock. I did not install it there.
PREDICT_FORECASTER=chronos makes it the default of predict.zabbix and of the predict_zabbix_metric
tool. The backtest does not read that variable, it takes --forecaster only.

The default model is amazon/chronos-3-tiny (Apache-2.0 code and weights, about 50 MB, downloaded from
Hugging Face on first use). PREDICT_MODEL picks another model of the same package, for example
amazon/chronos-bolt-tiny or amazon/chronos-3-mini. PREDICT_DEVICE picks the device, "cpu" by default.

This is a time-series model: it reads numbers and returns quantiles. It is not a chat model and it
does not go through Ollama. The chat model of agent/llm.py never sees the series, only the result.

Nothing heavy is imported until a forecast is asked for, so the rest of the project and its tests
run without the extra.

What is verified and what is not:
- Verified with the real package (chronos-forecasting 3.0.0, torch 2.16.0, Python 3.13, Apple M4, CPU):
  amazon/chronos-3-tiny through the whole backtest (predict/results/latest.md), and one forecast with
  amazon/chronos-bolt-tiny. The adapter needed no change after the first real run.
- Measured there: 23 to 32 ms per forecast of 48 steps once the model is loaded. The first forecast
  took 23 s with the download of the weights (47 MB on disk). With the weights on disk, importing the
  package and loading the model took 12 to 16 s.
- Verified offline: this file against a fake pipeline with the same call shape
  (tests/test_predict_openweights.py).
- Not verified: any other model, a GPU, Linux, and Python 3.11 or 3.12.
- Read, not tested: release 3.0.0 fails on Apple GPUs (MPS), which is why the device is "cpu".
- Chronos-Bolt was trained on the quantiles 0.1 to 0.9 only, so a wider band asked from it is clipped
  (it says so in a warning), and it warns above 64 steps ahead.
- With a history made of whole numbers, Chronos-3 answers in whole numbers too.

For a model from another package, write a function with the signature of predict/forecasters.py and
add it with forecasters.register().
"""

import importlib.util
import os

DEFAULT_MODEL = "amazon/chronos-3-tiny"
PACKAGE = "chronos"
HOW_TO_INSTALL = ("The open-weights forecaster needs the optional extra: run `uv sync --extra forecast` "
                  "(or `pip install chronos-forecasting`). It brings torch and transformers: about 0.8 GB on macOS arm64, "
                  "and about 3 GB to download on Linux, where the default torch wheel comes with the CUDA libraries. "
                  "The built-in forecasters (last, seasonal_naive, linear, seasonal_trend) need nothing.")


class MissingExtra(RuntimeError):
    """The optional package is not installed. The message says how to install it."""


def installed() -> bool:
    return importlib.util.find_spec(PACKAGE) is not None


def model_name() -> str:
    return os.environ.get("PREDICT_MODEL", "").strip() or DEFAULT_MODEL


def device() -> str:
    return os.environ.get("PREDICT_DEVICE", "").strip() or "cpu"


def licence(name: str) -> str:
    """The licence I read on the model card. I only read the cards of the amazon/chronos models."""
    if name.lower().startswith("amazon/chronos-"):
        return "Apache-2.0 (code of chronos-forecasting and weights, as the model card says)"
    return "not checked, read the model card"


def is_chronos3(name: str) -> bool:
    return "chronos-3" in name.lower()


_pipelines: dict[tuple[str, str], object] = {}


def load(name: str | None = None):
    """Load the model once per process and keep it."""
    name = name or model_name()
    where = device()
    if (name, where) not in _pipelines:
        try:
            import chronos
        except ImportError as exc:
            raise MissingExtra(HOW_TO_INSTALL) from exc
        loader = chronos.Chronos3Pipeline if is_chronos3(name) else chronos.BaseChronosPipeline
        _pipelines[name, where] = loader.from_pretrained(name, device_map=where)
    return _pipelines[name, where]


def as_input(values: list[float], name: str):
    """The history in the type the pipeline takes: a list of float32 arrays for Chronos-3, a tensor for the others."""
    if is_chronos3(name):
        import numpy

        return [numpy.asarray(values, dtype=numpy.float32)]
    import torch

    return torch.tensor(values, dtype=torch.float32)


def as_rows(quantiles) -> list[list[float]]:
    """Whatever the pipeline returns for one series, as plain rows: one row per step, one number per level.

    Chronos-3 returns a list with one tensor of shape (variates, steps, levels), the older pipelines one
    tensor of shape (series, steps, levels). Both become (steps, levels) once the outer dimensions of
    size one are dropped.
    """
    data = [q.tolist() if hasattr(q, "tolist") else q for q in quantiles] if isinstance(quantiles, (list, tuple)) \
        else quantiles.tolist()

    def depth(x) -> int:
        return 1 + depth(x[0]) if isinstance(x, (list, tuple)) and x else 0

    while depth(data) > 2:
        if len(data) != 1:
            raise ValueError("Expected the forecast of one series, got several.")
        data = data[0]
    return [[float(x) for x in row] for row in data]


def forecaster(pipeline=None, name: str | None = None, convert=None):
    """Build a forecaster with the signature of predict/forecasters.py around a pipeline.

    pipeline and convert are for tests: a fake model, and a function that leaves the values as a list.
    """
    from .forecasters import LEVELS, Forecast

    name = name or model_name()

    def forecast(values: list[float], horizon: int, season: int = 24, levels=LEVELS) -> Forecast:
        pipe = pipeline or load(name)
        inputs = convert(values) if convert else as_input(values, name)
        quantiles, _ = pipe.predict_quantiles(inputs, prediction_length=horizon,
                                              quantile_levels=[levels[0], 0.5, levels[1]])
        rows = as_rows(quantiles)
        if len(rows) != horizon or any(len(row) != 3 for row in rows):
            raise ValueError(f"The model returned {len(rows)} steps for a horizon of {horizon}.")
        return Forecast([r[1] for r in rows], [min(r[0], r[1]) for r in rows], [max(r[2], r[1]) for r in rows],
                        tuple(levels), name)

    return forecast


def versions() -> dict[str, str]:
    """Versions of the optional packages that are installed, for the report of a backtest."""
    from importlib import metadata

    found = {}
    for package in ("chronos-forecasting", "torch", "transformers", "numpy"):
        try:
            found[package] = metadata.version(package)
        except metadata.PackageNotFoundError:
            pass
    return found
