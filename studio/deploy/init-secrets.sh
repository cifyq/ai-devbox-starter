#!/bin/sh
set -eu
umask 077

write_once() {
  destination=$1
  shift
  if [ ! -s "$destination" ]; then
    temporary=$(mktemp "${destination}.XXXXXX")
    "$@" > "$temporary"
    mv "$temporary" "$destination"
  fi
}

random_hex() {
  od -An -v -N32 -tx1 /dev/urandom | tr -d ' \n'
}

random_key() {
  head -c 32 /dev/urandom | base64
}

connection_string() {
  printf 'Host=studio-db;Database=studio;Username=studio;Password=%s;GSS Encryption Mode=Disable' "$(cat /studio-db/password)"
}

write_once /studio-db/password random_hex
write_once /studio-runner/token random_hex
write_once /studio-api/runner-token cat /studio-runner/token
write_once /studio-api/database connection_string
write_once /studio-api/encryption-key random_key
chown postgres:postgres /studio-db/password
chmod 0444 /studio-runner/token
chown 1654:1654 /studio-api /studio-api/database /studio-api/encryption-key /studio-api/runner-token
chmod 0700 /studio-api
