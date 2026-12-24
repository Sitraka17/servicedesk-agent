"""The adapter of the open-weights model, against fake pipelines. The real package is never imported here."""

import sys
import types

import pytest

from predict import forecasters, openweights


class Tensor:
    """Just enough of a tensor: something with tolist()."""

    def __init__(self, data):
        self.data = data

    def tolist(self):
        return self.data


class FakePipeline:
    """Answers like the pipelines of the package: (quantiles, mean) for a list of series or one tensor."""

    def __init__(self, family="chronos-3"):
        self.family, self.calls = family, []

    def predict_quantiles(self, inputs, prediction_length=None, quantile_levels=None, **kwargs):
        self.calls.append({"inputs": inputs, "prediction_length": prediction_length,
                           "quantile_levels": quantile_levels, **kwargs})
        rows = [[100.0 + h - 5, 100.0 + h, 100.0 + h + 5] for h in range(prediction_length)]
        if self.family == "chronos-3":                 # a list with one tensor (variates, steps, levels)
            return [Tensor([rows])], [Tensor([[r[1] for r in rows]])]
        return Tensor([rows]), Tensor([[r[1] for r in rows]])   # one tensor (series, steps, levels)


@pytest.fixture(autouse=True)
def nothing_loaded(monkeypatch):
    monkeypatch.setattr(openweights, "_pipelines", {})
    monkeypatch.delenv("PREDICT_MODEL", raising=False)
    monkeypatch.delenv("PREDICT_DEVICE", raising=False)


@pytest.mark.parametrize("family", ["chronos-3", "bolt"])
def test_forecast_through_a_fake_pipeline(family):
    pipe = FakePipeline(family)
    forecast = openweights.forecaster(pipe, name="some/model", convert=list)
    f = forecast([1.0, 2.0, 3.0], 4, 24, (0.05, 0.95))
    assert f.median == [100.0, 101.0, 102.0, 103.0]
    assert f.lower == [95.0, 96.0, 97.0, 98.0] and f.upper == [105.0, 106.0, 107.0, 108.0]
    assert f.levels == (0.05, 0.95) and f.forecaster == "some/model"
    assert pipe.calls == [{"inputs": [1.0, 2.0, 3.0], "prediction_length": 4, "quantile_levels": [0.05, 0.5, 0.95]}]


def test_one_step_and_crossing_quantiles_still_give_an_ordered_band():
    class Crossed(FakePipeline):
        def predict_quantiles(self, inputs, prediction_length=None, quantile_levels=None, **kwargs):
            return Tensor([[[5.0, 4.0, 3.0]]]), None

    f = openweights.forecaster(Crossed(), convert=list)([1.0], 1)
    assert (f.lower, f.median, f.upper) == ([4.0], [4.0], [4.0])


def test_a_wrong_shape_is_an_error_not_a_wrong_forecast():
    with pytest.raises(ValueError, match="returned 4 steps for a horizon of 6"):
        class Short(FakePipeline):
            def predict_quantiles(self, inputs, prediction_length=None, quantile_levels=None, **kwargs):
                return super().predict_quantiles(inputs, 4, quantile_levels)

        openweights.forecaster(Short(), convert=list)([1.0], 6)
    with pytest.raises(ValueError, match="one series"):
        openweights.as_rows([Tensor([[[1.0, 2.0, 3.0]]]), Tensor([[[1.0, 2.0, 3.0]]])])


def test_missing_extra_says_how_to_install_it(monkeypatch):
    monkeypatch.setitem(sys.modules, "chronos", None)   # makes "import chronos" fail
    with pytest.raises(openweights.MissingExtra, match="uv sync --extra forecast"):
        openweights.forecaster()([1.0, 2.0], 3)


def fake_package(monkeypatch):
    loaded = []

    class Loader:
        def __init__(self, kind):
            self.kind = kind

        def from_pretrained(self, name, **kwargs):
            loaded.append((self.kind, name, kwargs))
            return FakePipeline("chronos-3" if self.kind == "chronos3" else "bolt")

    monkeypatch.setitem(sys.modules, "chronos", types.SimpleNamespace(
        Chronos3Pipeline=Loader("chronos3"), BaseChronosPipeline=Loader("base")))
    monkeypatch.setitem(sys.modules, "numpy", types.SimpleNamespace(
        float32="float32", asarray=lambda values, dtype: ("array", list(values), dtype)))
    monkeypatch.setitem(sys.modules, "torch", types.SimpleNamespace(
        float32="float32", tensor=lambda values, dtype: ("tensor", list(values), dtype)))
    return loaded


def test_default_model_loads_once_on_cpu(monkeypatch):
    loaded = fake_package(monkeypatch)
    forecast = forecasters.get("chronos")
    assert loaded == []                                  # nothing is loaded until a forecast is asked for
    forecast([1.0, 2.0], 2)
    forecast([1.0, 2.0], 2)
    assert loaded == [("chronos3", "amazon/chronos-3-tiny", {"device_map": "cpu"})]
    pipe = openweights.load()
    assert pipe.calls[0]["inputs"] == [("array", [1.0, 2.0], "float32")]   # a list of float32 arrays


def test_model_and_device_come_from_the_environment(monkeypatch):
    loaded = fake_package(monkeypatch)
    monkeypatch.setenv("PREDICT_MODEL", "amazon/chronos-bolt-tiny")
    monkeypatch.setenv("PREDICT_DEVICE", "cuda")
    f = forecasters.get("chronos")([1.0, 2.0], 2)
    assert loaded == [("base", "amazon/chronos-bolt-tiny", {"device_map": "cuda"})]
    assert f.forecaster == "amazon/chronos-bolt-tiny" and len(f.median) == 2
    assert openweights.load().calls[0]["inputs"] == ("tensor", [1.0, 2.0], "float32")   # one tensor


def test_the_real_package_is_not_needed_for_these_tests():
    assert openweights.DEFAULT_MODEL == "amazon/chronos-3-tiny" and isinstance(openweights.installed(), bool)
    assert isinstance(openweights.versions(), dict)


def test_licence_is_given_only_for_the_models_whose_card_was_read(monkeypatch):
    assert openweights.licence("amazon/chronos-3-tiny").startswith("Apache-2.0")
    assert openweights.licence("amazon/chronos-bolt-tiny").startswith("Apache-2.0")
    assert openweights.licence("someone/other-model").startswith("not checked")
    assert openweights.device() == "cpu"
    monkeypatch.setenv("PREDICT_DEVICE", "cuda")
    assert openweights.device() == "cuda"
