import pytest


@pytest.fixture(autouse=True)
def _no_model_downloads(monkeypatch):
    """Tests never download the face models; the optional real-model test brings its own."""
    import luna_vision.recognition as recognition

    def refuse(*_a, **_k):
        raise OSError("downloads disabled in tests")

    monkeypatch.setattr(recognition.urllib.request, "urlretrieve", refuse)
