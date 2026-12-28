/**
 * TeleMemo E2EE — Pure-JS Zero-Dependency Authenticated Encryption
 * Algorithm: PBKDF2-HMAC-SHA256 + SHA-256-CTR + Encrypt-then-MAC (HMAC-SHA256)
 *
 * Why Pure-JS?
 * Browser WebCrypto `crypto.subtle` is blocked on plain `http://<IP>:8080`,
 * whereas `crypto.getRandomValues` works on both HTTP and HTTPS.
 * This module guarantees true client-side end-to-end encryption everywhere:
 * the passphrase NEVER leaves your phone or computer browser.
 */
(function (root) {
  "use strict";

  const K = new Uint32Array([
    0x428a2f98, 0x71374491, 0xb5c0fbcf, 0xe9b5dba5, 0x3956c25b, 0x59f111f1, 0x923f82a4, 0xab1c5ed5,
    0xd807aa98, 0x12835b01, 0x243185be, 0x550c7dc3, 0x72be5d74, 0x80deb1fe, 0x9bdc06a7, 0xc19bf174,
    0xe49b69c1, 0xefbe4786, 0x0fc19dc6, 0x240ca1cc, 0x2de92c6f, 0x4a7484aa, 0x5cb0a9dc, 0x76f988da,
    0x983e5152, 0xa831c66d, 0xb00327c8, 0xbf597fc7, 0xc6e00bf3, 0xd5a79147, 0x06ca6351, 0x14292967,
    0x27b70a85, 0x2e1b2138, 0x4d2c6dfc, 0x53380d13, 0x650a7354, 0x766a0abb, 0x81c2c92e, 0x92722c85,
    0xa2bfe8a1, 0xa81a664b, 0xc24b8b70, 0xc76c51a3, 0xd192e819, 0xd6990624, 0xf40e3585, 0x106aa070,
    0x19a4c116, 0x1e376c08, 0x2748774c, 0x34b0bcb5, 0x391c0cb3, 0x4ed8aa4a, 0x5b9cca4f, 0x682e6ff3,
    0x748f82ee, 0x78a5636f, 0x84c87814, 0x8cc70208, 0x90befffa, 0xa4506ceb, 0xbef9a3f7, 0xc67178f2,
  ]);

  const W_BUF = new Uint32Array(64);

  class Sha256 {
    constructor() {
      this.h0 = 0x6a09e667;
      this.h1 = 0xbb67ae85;
      this.h2 = 0x3c6ef372;
      this.h3 = 0xa54ff53a;
      this.h4 = 0x510e527f;
      this.h5 = 0x9b05688c;
      this.h6 = 0x1f83d9ab;
      this.h7 = 0x5be0cd19;
      this.buf = new Uint8Array(64);
      this.bufLen = 0;
      this.totalLen = 0;
    }

    _compress(block, offset) {
      const w = W_BUF;
      for (let i = 0; i < 16; i++) {
        const j = offset + (i << 2);
        w[i] = ((block[j] << 24) | (block[j + 1] << 16) | (block[j + 2] << 8) | block[j + 3]) >>> 0;
      }
      for (let i = 16; i < 64; i++) {
        const w15 = w[i - 15];
        const w2 = w[i - 2];
        const s0 = ((w15 >>> 7) | (w15 << 25)) ^ ((w15 >>> 18) | (w15 << 14)) ^ (w15 >>> 3);
        const s1 = ((w2 >>> 17) | (w2 << 15)) ^ ((w2 >>> 19) | (w2 << 13)) ^ (w2 >>> 10);
        w[i] = (w[i - 16] + s0 + w[i - 7] + s1) >>> 0;
      }

      let a = this.h0;
      let b = this.h1;
      let c = this.h2;
      let d = this.h3;
      let e = this.h4;
      let f = this.h5;
      let g = this.h6;
      let h = this.h7;

      for (let i = 0; i < 64; i++) {
        const S1 = ((e >>> 6) | (e << 26)) ^ ((e >>> 11) | (e << 21)) ^ ((e >>> 25) | (e << 7));
        const ch = (e & f) ^ (~e & g);
        const t1 = (h + S1 + ch + K[i] + w[i]) >>> 0;
        const S0 = ((a >>> 2) | (a << 30)) ^ ((a >>> 13) | (a << 19)) ^ ((a >>> 22) | (a << 10));
        const maj = (a & b) ^ (a & c) ^ (b & c);
        const t2 = (S0 + maj) >>> 0;

        h = g;
        g = f;
        f = e;
        e = (d + t1) >>> 0;
        d = c;
        c = b;
        b = a;
        a = (t1 + t2) >>> 0;
      }

      this.h0 = (this.h0 + a) >>> 0;
      this.h1 = (this.h1 + b) >>> 0;
      this.h2 = (this.h2 + c) >>> 0;
      this.h3 = (this.h3 + d) >>> 0;
      this.h4 = (this.h4 + e) >>> 0;
      this.h5 = (this.h5 + f) >>> 0;
      this.h6 = (this.h6 + g) >>> 0;
      this.h7 = (this.h7 + h) >>> 0;
    }

    update(data) {
      let offset = 0;
      const len = data.length;
      this.totalLen += len;

      if (this.bufLen > 0) {
        const take = Math.min(64 - this.bufLen, len);
        this.buf.set(data.subarray(0, take), this.bufLen);
        this.bufLen += take;
        offset += take;
        if (this.bufLen === 64) {
          this._compress(this.buf, 0);
          this.bufLen = 0;
        }
      }

      while (offset + 64 <= len) {
        this._compress(data, offset);
        offset += 64;
      }

      if (offset < len) {
        const rem = len - offset;
        this.buf.set(data.subarray(offset), 0);
        this.bufLen = rem;
      }
      return this;
    }

    digest() {
      const bitLenHi = Math.floor(this.totalLen / 0x20000000);
      const bitLenLo = (this.totalLen << 3) >>> 0;

      const pad = new Uint8Array(this.bufLen < 56 ? 64 - this.bufLen : 128 - this.bufLen);
      pad[0] = 0x80;
      const pLen = pad.length;
      pad[pLen - 8] = (bitLenHi >>> 24) & 0xff;
      pad[pLen - 7] = (bitLenHi >>> 16) & 0xff;
      pad[pLen - 6] = (bitLenHi >>> 8) & 0xff;
      pad[pLen - 5] = bitLenHi & 0xff;
      pad[pLen - 4] = (bitLenLo >>> 24) & 0xff;
      pad[pLen - 3] = (bitLenLo >>> 16) & 0xff;
      pad[pLen - 2] = (bitLenLo >>> 8) & 0xff;
      pad[pLen - 1] = bitLenLo & 0xff;

      this.update(pad);

      const out = new Uint8Array(32);
      const hs = [this.h0, this.h1, this.h2, this.h3, this.h4, this.h5, this.h6, this.h7];
      for (let i = 0; i < 8; i++) {
        out[i * 4] = (hs[i] >>> 24) & 0xff;
        out[i * 4 + 1] = (hs[i] >>> 16) & 0xff;
        out[i * 4 + 2] = (hs[i] >>> 8) & 0xff;
        out[i * 4 + 3] = hs[i] & 0xff;
      }
      return out;
    }
  }

  function sha256(bytes) {
    return new Sha256().update(bytes).digest();
  }

  function hmacPrepare(keyBytes) {
    const k = keyBytes.length > 64 ? sha256(keyBytes) : keyBytes;
    const ipad = new Uint8Array(64);
    const opad = new Uint8Array(64);
    for (let i = 0; i < 64; i++) {
      const b = i < k.length ? k[i] : 0;
      ipad[i] = b ^ 0x36;
      opad[i] = b ^ 0x5c;
    }
    return { ipad, opad };
  }

  function hmacSha256(keyBytes, ...chunks) {
    const { ipad, opad } = hmacPrepare(keyBytes);
    const inner = new Sha256().update(ipad);
    for (const c of chunks) inner.update(c);
    const innerHash = inner.digest();
    return new Sha256().update(opad).update(innerHash).digest();
  }

  function pbkdf2Sha256(passBytes, saltBytes, iterations, dkLen) {
    const { ipad, opad } = hmacPrepare(passBytes);
    const blocks = Math.ceil(dkLen / 32);
    const out = new Uint8Array(blocks * 32);
    const saltBlock = new Uint8Array(saltBytes.length + 4);
    saltBlock.set(saltBytes, 0);

    for (let b = 1; b <= blocks; b++) {
      saltBlock[saltBytes.length] = (b >>> 24) & 0xff;
      saltBlock[saltBytes.length + 1] = (b >>> 16) & 0xff;
      saltBlock[saltBytes.length + 2] = (b >>> 8) & 0xff;
      saltBlock[saltBytes.length + 3] = b & 0xff;

      let u = new Sha256()
        .update(opad)
        .update(new Sha256().update(ipad).update(saltBlock).digest())
        .digest();
      const t = new Uint8Array(u);

      for (let i = 1; i < iterations; i++) {
        u = new Sha256()
          .update(opad)
          .update(new Sha256().update(ipad).update(u).digest())
          .digest();
        for (let j = 0; j < 32; j++) t[j] ^= u[j];
      }
      out.set(t, (b - 1) * 32);
    }
    return out.subarray(0, dkLen);
  }

  function randomBytes(n) {
    const arr = new Uint8Array(n);
    if (typeof crypto !== "undefined" && crypto.getRandomValues) {
      crypto.getRandomValues(arr);
    } else if (typeof require === "function") {
      const nodeCrypto = require("crypto");
      arr.set(nodeCrypto.randomBytes(n));
    } else {
      throw new Error("当前运行环境缺少安全随机数生成器");
    }
    return arr;
  }

  function toHex(bytes) {
    let s = "";
    for (let i = 0; i < bytes.length; i++) {
      s += bytes[i].toString(16).padStart(2, "0");
    }
    return s;
  }

  function fromHex(hex) {
    const clean = String(hex || "").trim();
    if (clean.length % 2 !== 0) throw new Error("无效的十六进制数据");
    const out = new Uint8Array(clean.length / 2);
    for (let i = 0; i < out.length; i++) {
      out[i] = parseInt(clean.slice(i * 2, i * 2 + 2), 16);
    }
    return out;
  }

  function toBase64(bytes) {
    let bin = "";
    const step = 0x8000;
    for (let i = 0; i < bytes.length; i += step) {
      bin += String.fromCharCode.apply(null, bytes.subarray(i, i + step));
    }
    if (typeof btoa === "function") return btoa(bin);
    return Buffer.from(bytes).toString("base64");
  }

  function fromBase64(b64) {
    if (typeof atob === "function") {
      const bin = atob(b64);
      const out = new Uint8Array(bin.length);
      for (let i = 0; i < bin.length; i++) out[i] = bin.charCodeAt(i);
      return out;
    }
    return new Uint8Array(Buffer.from(b64, "base64"));
  }

  function constantTimeEqual(a, b) {
    if (a.length !== b.length) return false;
    let diff = 0;
    for (let i = 0; i < a.length; i++) diff |= a[i] ^ b[i];
    return diff === 0;
  }

  const HEADER_TAG = new TextEncoder().encode("TM-E2EE-V1:");
  const DEFAULT_ITERS = 10000;

  function xorKeystream(inputBytes, encKey, nonce) {
    const out = new Uint8Array(inputBytes.length);
    const blockIn = new Uint8Array(32 + 16 + 8);
    blockIn.set(encKey, 0);
    blockIn.set(nonce, 32);

    let counter = 0;
    let offset = 0;
    const total = inputBytes.length;

    while (offset < total) {
      const hi = Math.floor(counter / 0x100000000);
      const lo = counter >>> 0;
      blockIn[48] = (hi >>> 24) & 0xff;
      blockIn[49] = (hi >>> 16) & 0xff;
      blockIn[50] = (hi >>> 8) & 0xff;
      blockIn[51] = hi & 0xff;
      blockIn[52] = (lo >>> 24) & 0xff;
      blockIn[53] = (lo >>> 16) & 0xff;
      blockIn[54] = (lo >>> 8) & 0xff;
      blockIn[55] = lo & 0xff;

      const ks = sha256(blockIn);
      const take = Math.min(32, total - offset);
      for (let i = 0; i < take; i++) {
        out[offset + i] = inputBytes[offset + i] ^ ks[i];
      }
      offset += take;
      counter++;
    }
    return out;
  }

  function encryptBytes(plainBytes, passphrase) {
    const pass = String(passphrase || "");
    if (!pass) throw new Error("请先设置端到端加密口令");
    const raw = plainBytes instanceof Uint8Array ? plainBytes : new Uint8Array(plainBytes);
    const salt = randomBytes(16);
    const nonce = randomBytes(16);
    const dk = pbkdf2Sha256(new TextEncoder().encode(pass), salt, DEFAULT_ITERS, 64);
    const encKey = dk.subarray(0, 32);
    const macKey = dk.subarray(32, 64);

    const cipherBytes = xorKeystream(raw, encKey, nonce);
    const mac = hmacSha256(macKey, HEADER_TAG, salt, nonce, cipherBytes);

    const meta = JSON.stringify({
      v: 1,
      iters: DEFAULT_ITERS,
      salt: toHex(salt),
      nonce: toHex(nonce),
      mac: toHex(mac),
    });
    return { cipherBytes, meta };
  }

  function decryptBytes(cipherBytes, metaStr, passphrase) {
    const pass = String(passphrase || "");
    if (!pass) throw new Error("请输入端到端解密口令");
    let meta;
    try {
      meta = typeof metaStr === "string" ? JSON.parse(metaStr) : metaStr;
    } catch {
      throw new Error("密次元数据损坏");
    }
    if (!meta || meta.v !== 1 || !meta.salt || !meta.nonce || !meta.mac) {
      throw new Error("不支持的密文版本");
    }

    const raw = cipherBytes instanceof Uint8Array ? cipherBytes : new Uint8Array(cipherBytes);
    const salt = fromHex(meta.salt);
    const nonce = fromHex(meta.nonce);
    const tag = fromHex(meta.mac);
    const iters = Math.min(200000, Math.max(1000, Number(meta.iters) || DEFAULT_ITERS));

    const dk = pbkdf2Sha256(new TextEncoder().encode(pass), salt, iters, 64);
    const encKey = dk.subarray(0, 32);
    const macKey = dk.subarray(32, 64);

    const expected = hmacSha256(macKey, HEADER_TAG, salt, nonce, raw);
    if (!constantTimeEqual(tag, expected)) {
      throw new Error("解密口令错误或数据完整性校验失败");
    }
    return xorKeystream(raw, encKey, nonce);
  }

  function encryptText(text, passphrase) {
    const plainBytes = new TextEncoder().encode(String(text ?? ""));
    const { cipherBytes, meta } = encryptBytes(plainBytes, passphrase);
    return { cipherB64: toBase64(cipherBytes), meta };
  }

  function decryptText(cipherB64, metaStr, passphrase) {
    const cipherBytes = fromBase64(String(cipherB64 || ""));
    const plainBytes = decryptBytes(cipherBytes, metaStr, passphrase);
    return new TextDecoder().decode(plainBytes);
  }

  const api = {
    sha256,
    hmacSha256,
    pbkdf2Sha256,
    encryptBytes,
    decryptBytes,
    encryptText,
    decryptText,
    toHex,
    fromHex,
    toBase64,
    fromBase64,
  };

  if (typeof module !== "undefined" && module.exports) {
    module.exports = api;
  } else {
    root.TeleE2EE = api;
  }
})(typeof window !== "undefined" ? window : globalThis);
