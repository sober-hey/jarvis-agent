"""K0 runtime closure (store, guards, service).

Kept import-light on purpose: ``jarvis.repository`` and ``jarvis.worker`` import
``jarvis.mode`` (not this package) for the ``JARVIS_K0_MODE`` switch, so no
import cycle is introduced by the runtime layer importing them.
"""
