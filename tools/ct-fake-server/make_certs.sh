#!/bin/bash
# Makes a throwaway test certificate authority (CA) and one server certificate signed by it.
#
# WHY: both SDKs only speak https. So the fake server needs a certificate, and the test app (or
# the simulator) must trust whoever signed it. That signer is this CA.
#
# Nothing here is secret and nothing is stored in the repo: the keys are made fresh on the
# machine that runs the tests and are thrown away with the folder.
#
# The server certificate is valid for:
#   ctfake.test, *.ctfake.test   the names test apps use              (example: b.ctfake.test)
#   localhost, 127.0.0.1         the same machine                     (iOS simulator, scripts)
#   10.0.2.2                     "the computer" as an Android emulator sees it
#   real CleverTap names         ONLY so the leak guard can read a leaked request and name the
#                                account that sent it. See proxy.py. A device trusts this
#                                certificate only if the test CA was added to it on purpose.
#
# usage: make_certs.sh <output folder>
#   result: <folder>/ca.pem (give this to the app or simulator), server.pem, server.key
set -euo pipefail
OUT=$1
mkdir -p "$OUT"
cd "$OUT"

cat > ca.cnf <<'CNF'
[req]
distinguished_name = dn
x509_extensions = v3_ca
prompt = no
[dn]
CN = CleverTap Fake Server Test CA
[v3_ca]
basicConstraints = critical,CA:TRUE
keyUsage = critical,keyCertSign,cRLSign
subjectKeyIdentifier = hash
CNF

NAMES="DNS:ctfake.test,DNS:*.ctfake.test,DNS:localhost,IP:127.0.0.1,IP:10.0.2.2"
NAMES="$NAMES,DNS:clevertap-prod.com,DNS:*.clevertap-prod.com,DNS:wzrkt.com,DNS:*.wzrkt.com,DNS:clevertap.com,DNS:*.clevertap.com"
printf "subjectAltName=%s\nbasicConstraints=CA:FALSE\nextendedKeyUsage=serverAuth\n" "$NAMES" > server.cnf

# 30 days: long enough for any run, and far below the 398-day limit iOS puts on certificates.
openssl req -x509 -newkey rsa:2048 -nodes -sha256 -days 30 -keyout ca.key -out ca.pem -config ca.cnf 2>/dev/null
openssl req -newkey rsa:2048 -nodes -keyout server.key -out server.csr -subj "/CN=ctfake.test" 2>/dev/null
openssl x509 -req -sha256 -in server.csr -CA ca.pem -CAkey ca.key -CAcreateserial -days 30 \
  -out server.pem -extfile server.cnf 2>/dev/null
openssl verify -CAfile ca.pem server.pem >/dev/null
echo "certificates made in $OUT (give ca.pem to the test app or simulator)"
