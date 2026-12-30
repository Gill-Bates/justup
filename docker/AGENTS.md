# Docker rules
Repository rules apply; the root `AGENTS.md` owns the release-image, wheel and scanner rules, and
`.github/AGENTS.md` the pipeline wiring.
- `Dockerfile` is multi-stage (wheels, dependencies, Nmap, signal-cli and libsignal, runtime). Check
  changes with `docker build --check -f docker/Dockerfile .`. Never run the arm64 build locally.
- `.dockerignore` is a whitelist. A file the build reads must be listed there, and nothing else enters
  the context.
- Every build input is pinned or verified (digest, checksum, signature); `libsignal-pins.txt` pins the
  native library, `vendor/sslyze/patches` and `vendor/wheels` hold reviewed build inputs. Do not
  replace a pin with a floating reference.
- The runtime image contains no build tools, caches or source trees (`tools/verify-runtime-image.py`).
- `entrypoint.sh` drops privileges without a root fallback and starts `nmap-worker.sh` as root next to the
  unprivileged web process. The worker alone holds `CAP_NET_RAW`; a worker failure never stops the
  web server (`tests/test_container_contract.py`, `tests/test_nmap_worker_supervisor.py`).
