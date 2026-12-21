"""uuid v7 generation — python mirror of the reference types/uuid.ts.

Byte-faithful bit layout: 48 bits of unix-ms timestamp, version 7, 12 bits
of randomness (randA), variant 10, 62 bits of randomness (randB). The python
brick runtime floor is 3.13 — stdlib uuid7 does not exist there (3.14+), so
the construction is explicit, exactly like the reference: no dependency, no
assumption, same physics.

Why app-side generation exists at all (FLE write path, piece 4.1): the key
subject must exist BEFORE sealing — an omitted uuid cannot wait for the
server-side uuidv7() default because the ciphertext binds the subject into
the envelope and the GCM AAD. Generated here, it rides the base insert.
"""
import os
import time


def new_uuid_v7() -> str:
    rand = os.urandom(10)
    rand_a = ((rand[0] << 8) | rand[1]) & 0xFFF
    rand_b = 0
    for i in range(2, 10):
        rand_b = (rand_b << 8) | rand[i]
    rand_b &= (1 << 62) - 1
    ts = int(time.time() * 1000)
    return (
        f"{ts >> 16:08x}-"
        f"{ts & 0xFFFF:04x}-"
        f"{0x7000 | rand_a:04x}-"
        f"{0x8000 | (rand_b >> 48):04x}-"
        f"{rand_b & 0xFFFFFFFFFFFF:012x}"
    )
