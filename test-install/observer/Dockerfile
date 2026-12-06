# Stack-sampler sidecar (D-3). Run only through hti.stacks.sidecar_argv: --network none,
# --cap-drop ALL --cap-add SYS_PTRACE, --read-only, --pid container:<gateway>.
# Reference the built image by digest in the run config (stacks_image = "name@sha256:...").
FROM python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016
RUN pip install --no-cache-dir py-spy==0.4.0
USER root
ENTRYPOINT []
