"""Secret provider implementations and factory.

Import the submodule you need (``primer.secret.factory``, ``primer.secret.placeholders``). The package itself imports
nothing: model modules read the placeholder grammar, and an eager provider import here closes a cycle through
``primer.int`` back to ``primer.model.workspace``.
"""
