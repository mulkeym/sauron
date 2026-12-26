"""Load the local search model.

Uploads, the settings test, the image build and the release check all load it
here, so a library change that breaks the model is fixed, and noticed, once.
"""


def _restore_attention_mask() -> None:
    """Give models back a function that transformers 5.25 no longer has.

    The Nomic model comes with its own code, which still calls it. It turns the
    padding mask (1 = text, 0 = padding) into values added to the attention
    scores, so padding never affects a passage's vector.
    """
    import torch
    from transformers import PreTrainedModel

    if hasattr(PreTrainedModel, "get_extended_attention_mask"):
        return

    def get_extended_attention_mask(self, attention_mask, input_shape, dtype=None):
        if attention_mask.dim() != 2:
            raise ValueError(f"Expected a padding mask of two dimensions, got shape {tuple(attention_mask.shape)}")
        dtype = dtype or self.dtype
        return (1.0 - attention_mask[:, None, None, :].to(dtype)) * torch.finfo(dtype).min

    PreTrainedModel.get_extended_attention_mask = get_extended_attention_mask


def load_embedding_model(name: str, **options):
    """Load a sentence-transformers model on the CPU, with the code it ships with."""
    from sentence_transformers import SentenceTransformer

    _restore_attention_mask()
    return SentenceTransformer(name, device="cpu", trust_remote_code=True, **options)
