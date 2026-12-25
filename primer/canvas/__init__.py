"""The agent canvas: Canvas Lang, the element catalog, the atomic batch and the service that keeps a session's canvas.

The core is pure (``lang``, ``catalog``, ``state``, ``ops``, ``decompile``, ``html_check``): plain functions over plain
data. Around it sit the parts that touch storage, the event log and the session log: ``settings``, ``service`` (with
``records``), ``wait``, ``delivery`` (with ``blocks``).
"""
