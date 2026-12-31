Do not send ``++read eoi`` when reading the status byte of an instrument behind
a Prologix adapter. It made the instrument talk too early, so the response to a
query could no longer be read after polling with ``read_stb``.
