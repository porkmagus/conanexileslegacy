# Unsupported examples (historical)

These files are kept for reference only. **Do not deploy them as-is.**

| File | Why it is here |
| --- | --- |
| `upstream-multi-instance.yml` | The upstream image's Redis-based master/slave multi-instance example. This fork removed Redis and the master/slave controller; it will not run on this image. |
| `podman-compose.yml` | The upstream Podman variant. It was never tested against this runtime and references the upstream image. |

What to use instead:

- Several servers on one host: `examples/multi-instance/docker-compose.yml` (one
  container per server, separate volumes and ports, no shared state).
- One server with several legacy `-userdir` instances inside a single volume:
  `CONANEXILES_INSTANCENAME`. That mode exists for compatibility with upstream
  volumes and is not covered by the test suite; prefer separate containers.

If you want one of these paths supported, open an issue describing the
deployment and what you need from it. Support is decided by tests, not by hope.
