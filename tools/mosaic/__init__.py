"""Mosaic (escalante-bio/mosaic) — staging package marker.

Web-tier adapter registration (``register(adapter)``) is intentionally omitted
until the Modal app (``tools/mosaic/modal_app.py``) is deployed and passes
staging verification. Keeping this module free of ``register(adapter)`` ensures
Mosaic stays invisible to customer routes and the live catalog while its GPU
pipeline, metadata, and offline unit tests land for review.

See ``tools/mosaic/meta.py``, ``tools/mosaic/modal_app.py``, and
``tools/mosaic/run_pipeline.py``.
"""
