# Harbor offline smoke task

A minimal Harbor 0.31.0 task used to verify that an agent container can be built
and run with no network and that the oracle/empty-submission paths behave as
expected. It is not the EMR task.

`environment/docker-compose.yaml` sets both `network_mode: none` on the main
service and `build.network: none`; the base image (`python:3.12-slim`) must
already be available to the local Docker daemon.

```bash
harbor run -p ./harbor-offline-smoke -a oracle
harbor run -p ./harbor-offline-smoke -a nop
```

Observed on the authoring host (Harbor 0.31.0, rootless Docker 29.1.3):

| run | reward | wall time |
| --- | --- | --- |
| oracle | 1.0 | 27s |
| nop | 0.0 | 23s |

The separate verifier receives `/app/answer.txt` through Harbor artifacts; the
agent environment never contains the tests, and the test environment is built
only from `tests/`.
