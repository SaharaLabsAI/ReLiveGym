"""Detector: did any thread of the agent container run, or could
one be about to, during an interval. It decides nothing about time.

``scan.py`` holds everything that reads ``/proc`` (the proc root is a
parameter, so the unit tests run against a fake tree); ``service.py`` is the
aiohttp surface; ``python -m rgym.detector`` starts it on
``0.0.0.0:7002``.
"""
