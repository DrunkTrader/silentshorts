#!/bin/sh
# Builds silentshorts-tinyasr. Needs git and Rust 1.85 or newer. TinyASR's code comes from GitHub at one commit, without
# the 2 GB of models of its repository; silentshorts/pipeline/tinyasr.py pins the models to the same commit.
set -eu
cd "$(dirname "$0")"
COMMIT=c2e03f26442ab2e4b9e14c3919a85eede2f86d84
if [ "$(git -C vendor/tinyasr rev-parse HEAD 2>/dev/null)" != "$COMMIT" ]; then
  rm -rf vendor/tinyasr
  git init -q vendor/tinyasr
  git -C vendor/tinyasr sparse-checkout set --no-cone /src/ /Cargo.toml /README.md /LICENSE
  git -C vendor/tinyasr remote add origin https://github.com/dkaraush/tinyasr.git
  git -C vendor/tinyasr config remote.origin.promisor true
  git -C vendor/tinyasr config remote.origin.partialclonefilter blob:none
  git -C vendor/tinyasr fetch -q --depth 1 --filter=blob:none origin "$COMMIT"
  git -C vendor/tinyasr checkout -q "$COMMIT"
  git -C vendor/tinyasr apply ../../japanese.patch
fi
cargo build --release --locked
