#!/usr/bin/env python3
"""Extrae la clave privada RSA-1024 del CDM desde el freelog de va_extract
y construye el .wvd con pywidevine. Uso: extract_key.py <freelog_sign.bin> <modulus.bin> <client_id.bin> <out.wvd>"""
import struct, sys
from Crypto.PublicKey import RSA

freelog, modulus_f, client_id_f, out_f = sys.argv[1:5]
n = int.from_bytes(open(modulus_f, "rb").read(), "big")

data = open(freelog, "rb").read()
i = 0
p = None
while i + 4 <= len(data) and p is None:
    (sz,) = struct.unpack_from("<I", data, i); i += 4
    if sz == 0 or i + sz > len(data): break
    block = data[i:i+sz]; i += sz
    for j in range(0, len(block) - 64):
        for endian in ("little", "big"):
            c = int.from_bytes(block[j:j+64], endian)
            if c > 1 and n % c == 0:
                p = c
                break
        if p: break
if not p:
    sys.exit("no factor hallado")
q = n // p
if p > q: p, q = q, p
e = 65537
d = pow(e, -1, (p - 1) * (q - 1))
assert pow(pow(123456789, e, n), d, n) == 123456789, "d invalida"
print("factor p:", hex(p)[:30], "...")
print("p*q == n: OK | d verificada: OK")

key = RSA.construct((n, e, d, p, q))
der = key.export_key(format="DER")
open("device_key.der", "wb").write(der)
print("device_key.der:", len(der), "bytes")

import subprocess
r = subprocess.run([sys.executable, "-m", "pywidevine", "create-device",
                    "-t", "chrome", "-l", "3",
                    "-k", "device_key.der", "-c", client_id_f,
                    "-o", out_f], capture_output=True, text=True)
print(r.stdout, r.stderr)
sys.exit(r.returncode)
