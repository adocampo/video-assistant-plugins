#!/usr/bin/env python3
"""Busca la clave privada en el freelog:
   1) factores crudos p|n (ventanas de 64B)
   2) d cruda (ventanas de 128B) via: e*d-1 = k*phi, phi≈n => k≈(e*d)//n,
      luego p+q = n-phi+1 y D=(p+q)^2-4n debe ser cuadrado perfecto."""
import struct, sys
from math import isqrt

freelog = sys.argv[1]
n = int.from_bytes(open("/home/malevolent/development/video-assistant-plugins/va-nfl/tools/cdm-shim/modulus_ok.bin", "rb").read(), "big")
e = 65537

data = open(freelog, "rb").read()
i = 0
rec = 0
tested_d = 0
tested_f = 0
while i + 4 <= len(data):
    (sz,) = struct.unpack_from("<I", data, i); i += 4
    if sz == 0 or i + sz > len(data): break
    block = data[i:i+sz]; i += sz
    rec += 1
    # --- factores crudos ---
    for j in range(0, len(block) - 64):
        for endian in ("little", "big"):
            c = int.from_bytes(block[j:j+64], endian)
            tested_f += 1
            if 1 < c < n and n % c == 0:
                q = n // c
                print(f"FACTOR ({endian}) rec={rec} off={j}: {hex(c)[:40]}...")
                open("/home/malevolent/development/video-assistant-plugins/va-nfl/tools/cdm-shim/pq.txt", "w").write(f"{c}\n{q}\n")
                sys.exit(0)
    # --- dp/dq crudas (si el CDM usa CRT): e*dp-1 = k*(p-1), p≈sqrt(n) => k≈(e*dp)/sqrt(n)
    sqrt_n = isqrt(n)
    for j in range(0, len(block) - 64, 4):
        for endian in ("little", "big"):
            dp = int.from_bytes(block[j:j+64], endian)
            if dp.bit_length() < 450 or dp.bit_length() > 520 or dp % 2 == 0:
                continue
            ed1 = e * dp - 1
            k0 = ed1 // sqrt_n
            for k in range(max(1, k0 - 4), k0 + 5):
                if ed1 % k: continue
                p = ed1 // k + 1
                if p > 1 and n % p == 0:
                    print(f"dp HALLADA ({endian}) rec={rec} off={j}")
                    open("/home/malevolent/development/video-assistant-plugins/va-nfl/tools/cdm-shim/pq.txt", "w").write(f"{p}\n{n//p}\n")
                    sys.exit(0)
    # --- d cruda ---
    for j in range(0, len(block) - 128, 4):
        for endian in ("little", "big"):
            d = int.from_bytes(block[j:j+128], endian)
            if d.bit_length() < 900 or d % 2 == 0:
                continue
            tested_d += 1
            ed1 = e * d - 1
            k0 = ed1 // n
            for k in range(max(1, k0 - 3), k0 + 4):
                if ed1 % k: continue
                phi = ed1 // k
                s = n - phi + 1          # p + q
                if s <= 0: continue
                D = s * s - 4 * n
                if D <= 0: continue
                r = isqrt(D)
                if r * r == D and (s + r) % 2 == 0:
                    p = (s + r) // 2
                    if n % p == 0:
                        print(f"d HALLADA ({endian}) rec={rec} off={j}")
                        open("/home/malevolent/development/video-assistant-plugins/va-nfl/tools/cdm-shim/pq.txt", "w").write(f"{p}\n{n//p}\n")
                        sys.exit(0)
print(f"sin exito: recs={rec} factores_test={tested_f} d_test={tested_d}")
