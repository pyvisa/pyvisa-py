Avoid an ``IndexError`` when writing an empty buffer to a Prologix
instrument, and report the caller's byte count rather than the escaped
wire length.
