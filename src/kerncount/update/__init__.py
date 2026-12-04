"""In-app updater core (spec .scratch/auto-update/spec.md, "Contracts").

Import path rule: ``version``, ``paths``, ``net``, ``release``, ``check``, ``state``, ``log`` and ``prepare`` use
the standard library only (``truststore`` if present), so the GUI can import them without numpy. Only
``finalize`` (run inside a freshly built version folder) imports the scientific stack.
"""
