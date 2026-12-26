"""Installing the optional ONNX library must not opt in to background downloads."""

from types import SimpleNamespace

from context_hub import semantic


def test_background_models_stay_local_until_explicit_setup(monkeypatch):
    import sys

    seen = []

    def construct(**kwargs):
        seen.append(kwargs)
        return object()

    monkeypatch.setattr(semantic, "_MODEL_CACHE", {})
    monkeypatch.setattr(semantic, "_RERANKER_CACHE", {})
    monkeypatch.setitem(sys.modules, "fastembed", SimpleNamespace(TextEmbedding=construct))
    monkeypatch.setitem(sys.modules, "fastembed.rerank.cross_encoder", SimpleNamespace(TextCrossEncoder=construct))
    for load in [semantic.get_embedder, semantic.get_reranker]:
        seen.clear()
        load("existing")
        created = load("requested", download=True)
        assert load("requested") is created
        assert seen == [
            {"model_name": "existing", "local_files_only": True},
            {"model_name": "requested", "local_files_only": False},
        ]
