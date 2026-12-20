#!/usr/bin/env bash
# Makes the IBKR OAuth key files in a new folder "ibkr-keys" and prints the DH prime.
# Run in Git Bash on Windows (it includes openssl), or any Mac/Linux terminal.
# NEVER commit this folder: the private keys can trade your account.
set -euo pipefail
mkdir -p ibkr-keys && cd ibkr-keys
openssl genrsa -out private_signature.pem 2048
openssl rsa -in private_signature.pem -outform PEM -pubout -out public_signature.pem
openssl genrsa -out private_encryption.pem 2048
openssl rsa -in private_encryption.pem -outform PEM -pubout -out public_encryption.pem
openssl dhparam -out dhparam.pem 2048
openssl dhparam -in dhparam.pem -text -noout \
  | sed -n '/prime\|P:/,/generator\|G:/p' | grep -v 'prime\|P:\|generator\|G:' \
  | tr -d ' :\n' > dh_prime.txt
echo
echo "Done. Upload the three public files + dhparam.pem to IBKR."
echo "DH prime (secret IBKR_DH_PRIME) saved in ibkr-keys/dh_prime.txt"
