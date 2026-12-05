"""Live mode: clip a stream while it runs, from the OBS replay buffer.

Run it as its own process, ``python -m silentshorts.live`` (``--doctor`` checks
the setup). Off unless the ``live_obs`` feature is on. The API and the pipeline
never import this package, and obsws-python is imported only inside functions.
"""
