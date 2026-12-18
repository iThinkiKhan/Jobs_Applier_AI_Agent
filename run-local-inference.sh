#!/bin/sh
set -eu

project=$(CDPATH='' cd -- "$(dirname -- "$0")" && pwd)
exec sh "$project/run-micro.sh" "$@"
