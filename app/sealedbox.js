/* ScribeCrypto: libsodium-compatible sealed box (crypto_box_seal) in the browser, no network, no CDN.
 *
 * Script tag order (all local files, nothing is fetched at runtime):
 *   <script src="vendor/nacl-fast.min.js"></script>      tweetnacl 1.0.3 (public domain)   -> window.nacl
 *   <script src="vendor/blake2b-browser.js"></script>    blakejs 1.2.1 (MIT)               -> window.blakejs
 *   <script src="sealedbox.js"></script>                                                    -> window.ScribeCrypto
 *
 * ScribeCrypto.sealedBoxBase64(publicKeyBase64, message) -> base64( epk || crypto_box(message, nonce, pk, esk) )
 * where (epk, esk) is a fresh ephemeral X25519 key pair and nonce = BLAKE2b-24(epk || pk): exactly what GitHub's
 * Actions-secrets API (libsodium sealed box) expects. `message` is a string, encoded as UTF-8.
 */
(function (global) {
  'use strict';
  if (!global.nacl || !global.blakejs) {
    throw new Error('sealedbox.js needs vendor/nacl-fast.min.js and vendor/blake2b-browser.js loaded first');
  }

  function fromBase64(b64) {
    var bin = atob(String(b64).trim()), out = new Uint8Array(bin.length);
    for (var i = 0; i < bin.length; i++) out[i] = bin.charCodeAt(i);
    return out;
  }

  function toBase64(bytes) {
    var s = '';
    for (var i = 0; i < bytes.length; i += 0x8000) s += String.fromCharCode.apply(null, bytes.subarray(i, i + 0x8000));
    return btoa(s);
  }

  function sealedBoxBase64(publicKeyBase64, message) {
    var pk;
    try { pk = fromBase64(publicKeyBase64); } catch (e) { throw new Error('The repository public key is not valid base64.'); }
    if (pk.length !== global.nacl.box.publicKeyLength) {
      throw new Error('The repository public key must be 32 bytes, got ' + pk.length + '.');
    }
    var msg = new TextEncoder().encode(String(message));
    var eph = global.nacl.box.keyPair();                       // ephemeral key pair, random per call
    var both = new Uint8Array(64);
    both.set(eph.publicKey, 0); both.set(pk, 32);
    var nonce = global.blakejs.blake2b(both, null, 24);        // crypto_box_seal nonce
    var box = global.nacl.box(msg, nonce, pk, eph.secretKey);  // mac || ciphertext, as libsodium's crypto_box_easy
    var sealed = new Uint8Array(32 + box.length);
    sealed.set(eph.publicKey, 0); sealed.set(box, 32);
    eph.secretKey.fill(0);
    return toBase64(sealed);
  }

  global.ScribeCrypto = { sealedBoxBase64: sealedBoxBase64 };
})(typeof window !== 'undefined' ? window : this);
