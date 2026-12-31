Report ``VI_ERROR_CONN_LOST`` from ``clear()``, ``flush()`` and ``write()`` when
the connection is lost, instead of hanging or raising ``BrokenPipeError``, and
apply the timeout to writes.
